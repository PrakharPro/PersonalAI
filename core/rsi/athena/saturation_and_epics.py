"""Organ-pair saturation lock, dormant-organ telemetry, and Gen-2 multi-stage Superpower Epics."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
import contextlib
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

from core.rsi.athena.gen4_epics import GEN4_SINGULARITY_EPICS
from core.rsi.athena.gen5_to_8_epics import GEN5_TO_8_ENDGAME_EPICS
from core.rsi.config import run_git_sync

CANONICAL_CORE_SUBPACKAGES: frozenset[str] = frozenset({"cognition", "tools", "synapses", "security", "rag", "rsi"})
_EXEMPT_SATURATION_FILES: frozenset[str] = frozenset({"main.py", "core/brain.py"})

GEN2_SUPERPOWER_EPICS: tuple[dict[str, Any], ...] = (
    {
        "epic_id": "epic_live_verify_before_speak",
        "title": "Live Verify-Before-Speak in Main Chat",
        "stages": (
            {
                "slug": "epic1-brain-verify-before-speak", "title": "Epic 1.1: Live Verify-Before-Speak Guard in HybridBrain",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/brain.py",), "done_marker_file": "core/cognition/brain_claim_guard.py",
                "files_in_scope": ["core/brain.py", "core/cognition/brain_claim_guard.py", "tests/test_epic1_brain_claim_guard.py"],
                "problem_statement": "HybridBrain.respond() returns coding answers without verifying cited paths/symbols against disk.",
                "user_value": "Catches and annotates hallucinated file/symbol citations inside normal main chat responses.",
                "proposed_architecture": "Create core/cognition/brain_claim_guard.py (<=280 LOC) calling claim_verifier.verify_draft_claims(...) with fast latency cap and wiring a thin <=35 LOC hook inside HybridBrain.respond() in core/brain.py.",
                "entry_point_wiring": "Call brain_claim_guard.verify_and_annotate_reply(...) inside HybridBrain.respond() for coding replies containing backtick citations.",
                "acceptance_criteria": ["Fabricated citations in HybridBrain.respond() drafts are flagged/annotated", "Real existing citations pass untouched"],
            },
            {
                "slug": "epic1-belief-graph-chat-telemetry", "title": "Epic 1.2: Persist Live Chat Verifications to BeliefGraph",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 9,
                "parent_files": ("core/cognition/brain_claim_guard.py",), "done_marker_token": ("core/cognition/brain_claim_guard.py", "record_evidence"),
                "files_in_scope": ["core/cognition/brain_claim_guard.py", "core/belief_graph.py", "tests/test_epic1_belief_telemetry.py"],
                "problem_statement": "data/belief_graph.sqlite3 accumulates zero live evidence rows from real chat verifications.",
                "user_value": "Turns BeliefGraph into a living epistemic ledger fed by real chat claim audits.",
                "proposed_architecture": "Extend core/cognition/brain_claim_guard.py to record support/refute evidence rows via BeliefGraph.record_evidence(...) with fail-safe sqlite handling.",
                "entry_point_wiring": "Invoke BeliefGraph evidence recording inside verify_and_annotate_reply() in core/cognition/brain_claim_guard.py.",
                "acceptance_criteria": ["Verified and falsified chat claims persist support/refute records into BeliefGraph"],
            },
            {
                "slug": "epic1-workbench-claim-audit-ui", "title": "Epic 1.3: Workbench Claim-Audit Verification Banner",
                "track": "feature", "domain": "kiri_core", "priority": 8,
                "parent_files": ("core/cognition/brain_claim_guard.py", "web/src/components/ChatStage.tsx"), "done_marker_file": "web/src/components/chat/ClaimAuditBanner.tsx",
                "files_in_scope": ["web/src/components/ChatStage.tsx", "web/src/components/chat/ClaimAuditBanner.tsx", "tests/test_epic1_claim_audit_ui.py"],
                "problem_statement": "Users cannot see which file/symbol claims were verified or falsified inside Workbench Chat.",
                "user_value": "Shows compact verified/falsified citation badges right below coding replies.",
                "proposed_architecture": "Create web/src/components/chat/ClaimAuditBanner.tsx (<=200 LOC) rendering verified/falsified counts and expandable details.",
                "entry_point_wiring": "Mount ClaimAuditBanner in the Workbench chat message footer when claim metadata is present.",
                "acceptance_criteria": ["Typecheck and Vite build pass with interactive expandable banner"],
            },
        ),
    },
    {
        "epic_id": "epic_planner_parallel_fanout",
        "title": "Autonomous Multi-Step Plan Fan-Out",
        "stages": (
            {
                "slug": "epic2-planner-subagent-fanout", "title": "Epic 2.1: Parallel Plan Step Fan-Out Executor",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/planner.py",), "done_marker_file": "core/cognition/plan_fanout_executor.py",
                "files_in_scope": ["core/planner.py", "core/subagents.py", "core/cognition/plan_fanout_executor.py", "tests/test_epic2_plan_fanout.py"],
                "problem_statement": "Independent plan steps execute serially instead of fanning out concurrently across subagents.",
                "user_value": "Cuts multi-step task latency by running disjoint steps in parallel with merged summaries.",
                "proposed_architecture": "Create core/cognition/plan_fanout_executor.py (<=280 LOC) with dependency-wave grouping, bounded async fan-out, and deterministic merged output; wire thin hook into core/planner.py.",
                "entry_point_wiring": "Call plan_fanout_executor.execute_independent_wave(...) from core/planner.py.",
                "acceptance_criteria": ["3 independent steps execute concurrently in a single wave and merge cleanly"],
            },
            {
                "slug": "epic2-plan-belief-branch-scoring", "title": "Epic 2.2: Score Plan Branches with BeliefGraph",
                "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 9,
                "parent_files": ("core/cognition/plan_fanout_executor.py",), "done_marker_token": ("core/cognition/plan_fanout_executor.py", "BeliefGraph"),
                "files_in_scope": ["core/cognition/plan_fanout_executor.py", "tests/test_epic2_branch_scoring.py"],
                "problem_statement": "Parallel plan branches lack Bayesian confidence tracking across successes and failures.",
                "user_value": "Prunes disproven branches early and ranks verified plan outcomes.",
                "proposed_architecture": "Track branch success/failure evidence inside core/cognition/plan_fanout_executor.py via BeliefGraph.",
                "entry_point_wiring": "Update execute_independent_wave() to log branch outcomes into BeliefGraph when provided.",
                "acceptance_criteria": ["Failing branches drop below succeeding branches in BeliefGraph ranking"],
            },
        ),
    },
    {
        "epic_id": "epic_live_dev_wingman",
        "title": "Live Dev Wingman (Proactive Error Briefs)",
        "stages": (
            {
                "slug": "epic3-dev-wingman-detector", "title": "Epic 3.1: Unified Secret-Redacted DevWingmanDetector",
                "track": "new_instruments", "domain": "kiri_core", "priority": 10,
                "parent_files": ("core/steward.py",), "done_marker_file": "core/cognition/dev_wingman.py",
                "files_in_scope": ["core/steward.py", "core/cognition/dev_wingman.py", "tests/test_epic3_dev_wingman.py"],
                "problem_statement": "dev_log_tailer, git_velocity_sense, and semantic_clipboard emit isolated signals without unified diagnostic briefs.",
                "user_value": "Correlates tracebacks + git thrash + clipboard clues into redacted actionable fix briefs.",
                "proposed_architecture": "Create core/cognition/dev_wingman.py (<=300 LOC) fusing tracebacks, git velocity, and clipboard snippets with mandatory secret redaction and cooldowns; wire thin hook into core/steward.py.",
                "entry_point_wiring": "Call dev_wingman.build_diagnostic_brief(...) inside StewardEngine sweep in core/steward.py.",
                "acceptance_criteria": ["Redacts API keys/tokens across all merged inputs", "Produces structured diagnostic brief"],
            },
            {
                "slug": "epic3-wingman-blast-radius-patch-brief", "title": "Epic 3.2: Enrich Wingman Briefs with CodeGraph Blast Radius",
                "track": "new_instruments", "domain": "kiri_core", "priority": 9,
                "parent_files": ("core/cognition/dev_wingman.py",), "done_marker_token": ("core/cognition/dev_wingman.py", "query_code_graph"),
                "files_in_scope": ["core/cognition/dev_wingman.py", "tests/test_epic3_wingman_blast_radius.py"],
                "problem_statement": "Diagnostic briefs do not yet attach callers/blast-radius or FailureAutopsy invariants.",
                "user_value": "Tells you which upstream files are impacted before you touch a broken module.",
                "proposed_architecture": "Enrich build_diagnostic_brief() in core/cognition/dev_wingman.py using query_code_graph(mode='blast_radius') and FailureAutopsy rules.",
                "entry_point_wiring": "Attach blast_radius and avoidance_rules fields in dev_wingman.build_diagnostic_brief().",
                "acceptance_criteria": ["Brief includes blast_radius files for traceback symbols"],
            },
        ),
    },
    {
        "epic_id": "epic_mind_explorer_ui",
        "title": "Interactive Mind & Blast-Radius Explorer UI",
        "stages": (
            {
                "slug": "epic4-mind-explorer-api", "title": "Epic 4.1: Read-Only Mind & Blast-Radius API Routes",
                "track": "new_instruments", "domain": "kiri_core", "priority": 9,
                "parent_files": ("core/web_server.py",), "done_marker_file": "core/web_server_mind_routes.py",
                "files_in_scope": ["core/web_server.py", "core/web_server_mind_routes.py", "tests/test_epic4_mind_routes.py"],
                "problem_statement": "No HTTP API exposes BeliefGraph hypotheses or CodeGraph blast-radius data to the Workbench UI.",
                "user_value": "Powers live inspection of Kiri's reasoning confidence and file impact maps.",
                "proposed_architecture": "Create core/web_server_mind_routes.py (<=240 LOC) registering GET /api/mind/belief-graph and GET /api/mind/code-graph/blast-radius; wire route registration into core/web_server.py.",
                "entry_point_wiring": "Include mind routes in core/web_server.py app route builder.",
                "acceptance_criteria": ["Both read-only endpoints return safe JSON without path traversal"],
            },
            {
                "slug": "epic4-mind-explorer-panel", "title": "Epic 4.2: Interactive MindExplorerPanel in Celestia UI",
                "track": "feature", "domain": "celestia", "priority": 8,
                "parent_files": ("core/web_server_mind_routes.py", "web/src/views/CelestiaView.tsx"), "done_marker_file": "web/src/components/celestia/modules/MindExplorerPanel.tsx",
                "files_in_scope": ["web/src/views/CelestiaView.tsx", "web/src/components/celestia/modules/MindExplorerPanel.tsx", "tests/test_epic4_mind_panel.py"],
                "problem_statement": "BeliefGraph hypotheses and blast-radius maps are invisible in the desktop UI.",
                "user_value": "Visualizes competing hypotheses, confidence bars, and impacted files interactively.",
                "proposed_architecture": "Build web/src/components/celestia/modules/MindExplorerPanel.tsx (<=280 LOC) calling the mind API routes.",
                "entry_point_wiring": "Render MindExplorerPanel inside Celestia cockpit view.",
                "acceptance_criteria": ["Typecheck and Vite build succeed with interactive search input"],
            },
        ),
    },
    {
        "epic_id": "epic_live_replay_arena", "title": "Live Prompt & Routing A/B Replay Arena",
        "stages": ({
            "slug": "epic5-replay-arena-evaluator", "title": "Epic 5.1: Deterministic Prompt/Routing Replay Arena",
            "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 9,
            "parent_files": ("core/prompt_evolver.py",), "done_marker_file": "core/cognition/replay_arena.py",
            "files_in_scope": ["core/prompt_evolver.py", "core/cognition/replay_arena.py", "tests/test_epic5_replay_arena.py"],
            "problem_statement": "PromptEvolver mutates prompts without deterministic replay regression scoring.",
            "user_value": "Scores candidate prompts/routes against benchmark fixtures before promotion.",
            "proposed_architecture": "Create core/cognition/replay_arena.py (<=280 LOC) scoring candidate configs across deterministic task cases and latency thresholds; wire into core/prompt_evolver.py.",
            "entry_point_wiring": "Invoke replay_arena.score_candidate(...) inside PromptEvolver evaluation.",
            "acceptance_criteria": ["Computes score delta and rejects regressing candidates"],
        },),
    },
    {
        "epic_id": "epic_autonomous_bughunt_investigator", "title": "Multi-Hop Bug-Hunt Investigator",
        "stages": ({
            "slug": "epic6-multihop-bughunt-investigator", "title": "Epic 6.1: Multi-Hop Bug-Hunt Investigator",
            "track": "cognitive_intelligence", "domain": "kiri_core", "priority": 10,
            "parent_files": ("core/celestia_reasoner.py",), "done_marker_file": "core/cognition/bughunt_investigator.py",
            "files_in_scope": ["core/celestia_reasoner.py", "core/cognition/bughunt_investigator.py", "tests/test_epic6_bughunt_investigator.py"],
            "problem_statement": "Kiri lacks an end-to-end investigator fusing CodeGraph traversal, BeliefGraph falsification, and ClaimVerifier.",
            "user_value": "Localizes multi-hop root-cause files, disproves decoy hypotheses, and emits zero-hallucination diagnoses.",
            "proposed_architecture": "Create core/cognition/bughunt_investigator.py (<=320 LOC) with investigate_failure(repo_root, traceback_text, belief_graph=...) wired into core/celestia_reasoner.py.",
            "entry_point_wiring": "Call bughunt_investigator.investigate_failure(...) from core/celestia_reasoner.py.",
            "acceptance_criteria": ["Localizes parser.py in top-2 suspects with supported + refuted BeliefGraph rows and 0 falsified claims"],
        },),
    },
)


def _pair_key(a: str, b: str) -> tuple[str, str]:
    sa, sb = a.lower(), b.lower()
    return (sa, sb) if sa <= sb else (sb, sa)


def _recent_git_merge_files(repo_root: Path, limit: int = 15) -> list[list[str]]:
    try:
        proc = run_git_sync(repo_root, ["log", "--merges", "-m", "--first-parent", "-n", str(limit), "--name-only", "--pretty=format:---"], timeout_s=10.0)
        if proc.returncode != 0:
            return []
    except (subprocess.SubprocessError, OSError):
        return []
    batches, cur = [], []
    for raw in (proc.stdout or "").splitlines():
        line = raw.strip().replace("\\", "/")
        if line == "---":
            if cur:
                batches.append(cur); cur = []
        elif line:
            cur.append(line)
    if cur:
        batches.append(cur)
    return batches[:limit]


def _probe_dormant_organs(repo_root: Path) -> list[str]:
    bg_db = repo_root / "data" / "belief_graph.sqlite3"
    if not bg_db.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(bg_db)) as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone()[0])
        return ["core/belief_graph.py (0 rows in data/belief_graph.sqlite3)"] if cnt == 0 else []
    except sqlite3.Error:
        return ["core/belief_graph.py (unreadable belief_graph.sqlite3)"]


def compute_saturation_ledger(
    repo_root: Path,
    *,
    recent_merged: Sequence[Mapping[str, Any]] = (),
    active_runs: Sequence[Mapping[str, Any]] = (),
    file_touch_limit: int = 3,
) -> dict[str, Any]:
    """Summarize over-touched files, saturated organ pairs, active titles, and dormant organs."""
    root = Path(repo_root).resolve()
    file_counts: Counter[str] = Counter()
    pairs: set[tuple[str, str]] = set()
    active_titles: list[str] = []
    active_slugs: list[str] = []

    syn_dir = root / "core" / "synapses"
    if syn_dir.is_dir():
        for p in sorted(syn_dir.glob("*_synapse.py")):
            parts = [tok for tok in p.stem.replace("_synapse", "").split("_") if len(tok) >= 4]
            if len(parts) >= 2:
                pairs.add(_pair_key("_".join(parts[:2]), "_".join(parts[2:])))
            if len(parts) == 2:
                pairs.add(_pair_key(parts[0], parts[1]))

    batches: list[list[str]] = []
    for run in (recent_merged or ())[:15]:
        files = [str(f).replace("\\", "/").strip() for f in (run.get("changed_files") or run.get("files_in_scope") or ()) if str(f).strip()]
        if files:
            batches.append(files)
    if not batches:
        batches = _recent_git_merge_files(root, limit=15)

    for files in batches:
        core_stems: list[str] = []
        for rel in set(files):
            if not rel.endswith(".py") or rel.startswith("tests/"):
                continue
            if rel not in _EXEMPT_SATURATION_FILES:
                file_counts[rel] += 1
            if rel.startswith("core/"):
                core_stems.append(Path(rel).stem.lower())
        for i in range(len(core_stems)):
            for j in range(i + 1, len(core_stems)):
                if core_stems[i] != core_stems[j]:
                    pairs.add(_pair_key(core_stems[i], core_stems[j]))

    for run in active_runs or ():
        if ttl := str(run.get("title") or "").strip():
            active_titles.append(ttl)
        if slg := str(run.get("slug") or "").strip():
            active_slugs.append(slg)

    saturated_files = sorted(f for f, c in file_counts.items() if c >= max(2, int(file_touch_limit)))
    return {
        "saturated_files": saturated_files[:20],
        "saturated_pairs": [[a, b] for a, b in sorted(pairs)[:40]],
        "file_touch_counts": dict(file_counts.most_common(12)),
        "active_or_ready_titles": active_titles[:20],
        "active_or_ready_slugs": active_slugs[:20],
        "dormant_organs": _probe_dormant_organs(root),
    }


def is_proposal_saturated(
    files_in_scope: Sequence[str],
    ledger: Mapping[str, Any],
    *,
    is_epic: bool = False,
    is_darwin_fix: bool = False,
    has_user_pitch: bool = False,
) -> tuple[bool, str]:
    """Return `(True, reason)` when a non-Epic/non-Darwin proposal re-wires a saturated organ pair or file."""
    if is_epic or is_darwin_fix or has_user_pitch:
        return False, ""
    non_test = [str(f).replace("\\", "/").strip() for f in (files_in_scope or ()) if str(f).strip() and not str(f).replace("\\", "/").lower().startswith("tests/")]
    if not non_test:
        return False, ""
    sat_files = {str(f) for f in (ledger.get("saturated_files") or ())}
    sat_pairs = {_pair_key(p[0], p[1]) for p in (ledger.get("saturated_pairs") or ()) if len(p) == 2}
    stems = [Path(f).stem.lower() for f in non_test if f.startswith("core/") and not f.startswith("core/synapses/")]
    for i in range(len(stems)):
        for j in range(i + 1, len(stems)):
            pk = _pair_key(stems[i], stems[j])
            if pk in sat_pairs:
                return True, f"saturated_organ_pair:{pk[0]}<->{pk[1]}"
    existing_non_test = [f for f in non_test if not f.startswith("core/synapses/")]
    if existing_non_test and all(f in sat_files for f in existing_non_test):
        return True, f"saturated_target:{existing_non_test[0]}"
    return False, ""


def _stage_done(root: Path, stage: Mapping[str, Any]) -> bool:
    if (mf := stage.get("done_marker_file")) and (root / str(mf)).is_file():
        return True
    mt = stage.get("done_marker_token")
    if isinstance(mt, tuple) and len(mt) == 2 and (p := root / str(mt[0])).is_file():
        try:
            return str(mt[1]) in p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
    return False


def scan_next_epic_stages(repo_root: Path, *, claimed_text: str = "", cursor: int = 0, max_unlocked_level: int = 8) -> list[dict[str, Any]]:
    """Emit ONLY the next unlocked stage of each Superpower Epic (Gen-2/4/5-8) within `max_unlocked_level`."""
    root, claimed_low = Path(repo_root).resolve(), str(claimed_text or "").lower()
    epics = [ep for ep in ALL_SUPERPOWER_EPICS if int(ep.get("required_darwin_level") or 1) <= int(max_unlocked_level)]
    if epics:
        shift = max(0, int(cursor)) % len(epics)
        epics = epics[shift:] + epics[:shift]
    out: list[dict[str, Any]] = []
    for epic in epics:
        stages = list(epic["stages"])
        for idx, st in enumerate(stages, 1):
            if _stage_done(root, st):
                continue
            parents = tuple(st.get("parent_files") or ())
            if (parents and not all((root / p).is_file() for p in parents)) or str(st["slug"]).lower() in claimed_low or str(st["title"]).lower() in claimed_low:
                break
            out.append({**{k: v for k, v in st.items() if k not in ("done_marker_file", "done_marker_token", "parent_files")}, "epic_id": str(epic["epic_id"]), "stage_index": idx, "stage_total": len(stages), "touches_overlay": False})
            break
    return out


ALL_SUPERPOWER_EPICS: tuple[dict[str, Any], ...] = (*GEN2_SUPERPOWER_EPICS, *GEN4_SINGULARITY_EPICS, *GEN5_TO_8_ENDGAME_EPICS)


def infer_epic_metadata_for_blueprint(*, files_in_scope: Sequence[str] = (), slug: str = "", title: str = "") -> dict[str, Any] | None:
    """Infer `(epic_id, stage_index, stage_total, stage_slug)` for LLM-paraphrased Epic blueprints."""
    files_set = {str(f).replace("\\", "/").strip().lower() for f in (files_in_scope or ()) if str(f).strip()}
    stems = {Path(f).stem.lower() for f in files_set}
    slug_low, title_low = str(slug or "").strip().lower(), str(title or "").strip().lower()
    for ep in ALL_SUPERPOWER_EPICS:
        stages = list(ep["stages"])
        for idx, st in enumerate(stages, 1):
            mf = str(st.get("done_marker_file") or "").replace("\\", "/").strip().lower()
            mt = st.get("done_marker_token")
            mf_stem = Path(mf).stem.lower() if mf else ""
            hit = (
                (slug_low and slug_low == str(st["slug"]).lower())
                or (mf and (mf in files_set or (len(mf_stem) >= 8 and mf_stem in stems)))
                or (isinstance(mt, tuple) and len(mt) == 2 and str(mt[0]).lower() in files_set and str(mt[1]).lower() in title_low)
                or (st["slug"] == "epic1-brain-verify-before-speak" and ("brain_claim_guard" in title_low or ("verify-before-speak" in title_low and "hybridbrain" in title_low)))
                or (st["slug"] == "epic3-dev-wingman-detector" and ("devwingman" in title_low or "dev_wingman" in title_low))
                or (st["slug"] == "epic4-mind-explorer-api" and "mind" in title_low and "blast-radius" in title_low and "route" in title_low)
            )
            if hit:
                return {"epic_id": str(ep["epic_id"]), "stage_index": idx, "stage_total": len(stages), "stage_slug": str(st["slug"])}
    return None
