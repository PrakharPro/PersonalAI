from __future__ import annotations

from core.rsi.athena.bundle_coalescer import (
    build_bundled_proposal,
    classify_subsystem_lobe,
    coalesce_wave_bundles,
)
from core.rsi.athena.cabinet_summit import (
    CABINET_ATTENDEES,
    UpgradeCabinetSummitRunner,
)
from core.rsi.athena.chancellery import (
    ATHENA_ENTITY_ID,
    AthenaChancelleryConfig,
    AthenaChancelleryDaemon,
)
from core.rsi.athena.codebase_map import (
    VALID_ENGINEERING_TRACKS,
    classify_engineering_track,
    compute_track_quotas,
    detect_echo_only_templates_in_source,
    detect_hollow_stub_module,
    scan_codebase_health,
)
from core.rsi.athena.darwin_l5_mcts import run_darwin_l5_mcts
from core.rsi.athena.darwin_l6_alpha_evolve import run_darwin_l6_alpha_evolve
from core.rsi.athena.darwin_l7_godel_mdl import run_darwin_l7_godel_mdl
from core.rsi.athena.darwin_l8_nemesis import run_darwin_l8_nemesis
from core.rsi.athena.darwin_singularity import run_darwin_singularity
from core.rsi.athena.failure_diagnosis import diagnose_rsi_failure
from core.rsi.athena.gen4_epics import GEN4_SINGULARITY_EPICS
from core.rsi.athena.gen5_to_8_epics import GEN5_TO_8_ENDGAME_EPICS
from core.rsi.athena.frontier_scanner import (
    PRODUCT_HORIZON_THEMES,
    build_summit_frontier_packet,
    synthesize_evergreen_blueprints,
)
from core.rsi.athena.iq_gauntlet import (
    append_fitness_snapshot,
    evaluate_red_queen_gauntlet,
)
from core.rsi.athena.noosphere_substrates import (
    COGNITIVE_INTELLIGENCE_CATALYSTS,
    NEW_INSTRUMENT_AND_SENSE_CATALOG,
    scan_noosphere_frontiers,
)
from core.rsi.athena.preflight import (
    compile_athena_contract,
    format_athena_contract_for_prompt,
)
from core.rsi.athena.synaptogenesis import (
    KIRI_ORGAN_CATALOG,
    scan_organ_synaptogenesis,
)
from core.rsi.athena.pr_reviewer import (
    AthenaPRReviewer,
    PRReviewConfig,
    PRReviewVerdict,
    build_athena_review_repair_prompt,
    compute_effective_net_loc_cap,
    inspect_diff_engineering_gates,
)
from core.rsi.athena.ratchet_salvage import (
    inspect_worktree_ratchet_state,
    salvage_green_ratchet_prefix,
    slice_bundled_proposal,
)
from core.rsi.athena.routes import (
    build_athena_routes,
    handle_athena_chamber_conversation,
    handle_athena_chamber_invoke,
    is_athena_entity_id,
)

__all__ = [
    "ATHENA_ENTITY_ID",
    "AthenaChancelleryConfig",
    "AthenaChancelleryDaemon",
    "AthenaPRReviewer",
    "CABINET_ATTENDEES",
    "COGNITIVE_INTELLIGENCE_CATALYSTS",
    "GEN4_SINGULARITY_EPICS",
    "GEN5_TO_8_ENDGAME_EPICS",
    "KIRI_ORGAN_CATALOG",
    "NEW_INSTRUMENT_AND_SENSE_CATALOG",
    "PRReviewConfig",
    "PRReviewVerdict",
    "PRODUCT_HORIZON_THEMES",
    "UpgradeCabinetSummitRunner",
    "VALID_ENGINEERING_TRACKS",
    "append_fitness_snapshot",
    "build_athena_review_repair_prompt",
    "build_athena_routes",
    "build_bundled_proposal",
    "build_summit_frontier_packet",
    "classify_engineering_track",
    "classify_subsystem_lobe",
    "coalesce_wave_bundles",
    "compile_athena_contract",
    "compute_effective_net_loc_cap",
    "compute_track_quotas",
    "detect_echo_only_templates_in_source",
    "detect_hollow_stub_module",
    "diagnose_rsi_failure",
    "inspect_worktree_ratchet_state",
    "salvage_green_ratchet_prefix",
    "slice_bundled_proposal",
    "evaluate_red_queen_gauntlet",
    "format_athena_contract_for_prompt",
    "handle_athena_chamber_conversation",
    "handle_athena_chamber_invoke",
    "inspect_diff_engineering_gates",
    "is_athena_entity_id",
    "run_darwin_l5_mcts",
    "run_darwin_l6_alpha_evolve",
    "run_darwin_l7_godel_mdl",
    "run_darwin_l8_nemesis",
    "run_darwin_singularity",
    "scan_codebase_health",
    "scan_noosphere_frontiers",
    "scan_organ_synaptogenesis",
    "synthesize_evergreen_blueprints",
]
