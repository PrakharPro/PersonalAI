from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

from core.rsi.capability_scorecard import (
    compute_capability_scorecard,
    evaluate_proposal_impact,
)
from core.rsi.config import (
    is_forbidden_secret_path,
    is_protected_safety_path,
    sanitize_rsi_text,
)

logger = logging.getLogger("kiri.foresight_scanner")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

VALID_SCOPE_MODES: tuple[str, ...] = ("celestia_first", "celestia_only", "balanced")
VALID_DOMAINS: tuple[str, ...] = ("celestia", "kiri_core")

_CELESTIA_MARKERS: tuple[str, ...] = (
    "celestia",
    "shade",
    "conclave",
    "throne",
    "parliament",
    "ouroboros",
    "foresight",
    "prompt_evolver",
    "immune_system",
    "governor",
    "sentinel",
    "token_optimizer",
    "council",
    "ledger_audit",
    "simulation_arena",
    "tree_of_thought",
)
_CELESTIA_TITLE_MARKERS: tuple[str, ...] = (
    "celestia",
    "shade",
    "conclave",
    "throne",
    "parliament",
    "ouroboros",
    "arena",
    "logos",
    "ronova",
    "gremory",
    "naberius",
    "istaroth",
    "asmoday",
    "foresight",
    "evolver",
    "council",
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "across",
        "using", "when", "where", "over", "under", "more", "less", "only",
        "add", "adds", "added", "build", "make", "new", "next", "stage",
        "upgrade", "upgrades", "improve", "improvement", "implement", "support",
        "core", "test", "tests", "module", "modules", "file", "files", "item",
        "items", "data", "run", "runs", "system", "engine", "kiri", "via",
    }
)

_CODE_EXTS: frozenset[str] = frozenset(
    {
        ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".css", ".scss", ".html", ".json", ".toml", ".yaml", ".yml",
        ".md", ".rst", ".sql", ".sh", ".ps1", ".rs", ".go", ".svg",
    }
)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")
_DIFF_STAT_PIPE_RE = re.compile(
    r"([A-Za-z0-9_.\-/\\{}]+(?:\s*=>\s*[A-Za-z0-9_.\-/\\{}]+)?)\s*\|\s*(?:\d+|Bin\b)"
)
_DIFF_STAT_BRACE_RENAME_RE = re.compile(
    r"^([A-Za-z0-9_.\-/\\]*)\{([A-Za-z0-9_.\-/\\]+)\s*=>\s*([A-Za-z0-9_.\-/\\]+)\}([A-Za-z0-9_.\-/\\]*)$"
)
_DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.+?)\s+b/(.+?)\s*$", re.MULTILINE)
_DIFF_PLUS_MINUS_RE = re.compile(r"^(?:\+\+\+\s+b/|---\s+a/)(.+?)\s*$", re.MULTILINE)
_UNTRACKED_LIST_RE = re.compile(r"Untracked new files \(\d+\):\s*(.+)$", re.MULTILINE | re.IGNORECASE)
_REPO_PATH_REF_RE = re.compile(
    r"\b((?:core|tests|ui|web|plugins|scripts|evals|docs)/[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]+)\b",
    re.IGNORECASE,
)
_BB_STRING_RE = re.compile(
    r"^(?:\[(?P<id>[^\]]+)\]\s*)?(?:\((?P<kind>[a-z_]+)/(?P<prio>[a-z]+)\)\s*)?(?P<title>.+)$",
    re.IGNORECASE,
)
_BB_PRIO_SCORE: dict[str, int] = {
    "critical": 10,
    "urgent": 10,
    "high": 9,
    "normal": 7,
    "medium": 7,
    "low": 6,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_repo_path(raw: str) -> str:
    """Normalize a repository-relative path to clean POSIX form without leading `./`, `a/`, or `b/`."""
    val = str(raw or "").strip().strip("'\"`")
    if not val:
        return ""
    val = val.replace("\\", "/")
    while val.startswith("./"):
        val = val[2:]
    if val.startswith("a/") or val.startswith("b/"):
        # Only strip unified diff prefixes when the remainder is still a repo-like path
        rest = val[2:]
        if "/" in rest or Path(rest).suffix.lower() in _CODE_EXTS:
            val = rest
    while "//" in val:
        val = val.replace("//", "/")
    if val == "/dev/null" or val.startswith("..."):
        return ""
    return val.strip()


def _is_plausible_repo_path(path: str) -> bool:
    if not path or "..." in path or path.startswith("/"):
        return False
    if any(ch in path for ch in ("|", "\n", "\r", "\t", " ", "<", ">", "*", "?")):
        return False
    if "/" in path:
        tail = path.rstrip("/").rsplit("/", 1)[-1]
        if path.endswith("/"):
            return bool(tail) and tail not in (".", "..")
        return bool(tail) and (Path(tail).suffix.lower() in _CODE_EXTS or "." not in tail)
    return Path(path).suffix.lower() in _CODE_EXTS


def _expand_rename_token(raw_token: str) -> set[str]:
    tok = raw_token.strip().replace("\\", "/")
    out: set[str] = set()
    if "=>" not in tok:
        norm = normalize_repo_path(tok)
        if _is_plausible_repo_path(norm):
            out.add(norm)
        return out

    m_brace = _DIFF_STAT_BRACE_RENAME_RE.match(tok)
    if m_brace:
        pre, old_mid, new_mid, suf = m_brace.groups()
        for mid in (old_mid, new_mid):
            cand = normalize_repo_path(f"{pre}{mid}{suf}")
            if _is_plausible_repo_path(cand):
                out.add(cand)
        return out

    parts = tok.split("=>")
    for p in parts:
        cand = normalize_repo_path(p)
        if _is_plausible_repo_path(cand):
            out.add(cand)
    return out


def extract_diff_paths(text: str) -> set[str]:
    """Parse repository file paths from multi-line or sanitized single-line git diff/stat text."""
    raw = str(text or "")
    if not raw.strip():
        return set()
    found: set[str] = set()

    for m in _DIFF_GIT_HEADER_RE.finditer(raw):
        for g in (m.group(1), m.group(2)):
            norm = normalize_repo_path(g)
            if _is_plausible_repo_path(norm):
                found.add(norm)

    for m in _DIFF_PLUS_MINUS_RE.finditer(raw):
        norm = normalize_repo_path(m.group(1))
        if _is_plausible_repo_path(norm):
            found.add(norm)

    for m in _DIFF_STAT_PIPE_RE.finditer(raw):
        found.update(_expand_rename_token(m.group(1)))

    for m in _UNTRACKED_LIST_RE.finditer(raw):
        chunk = m.group(1)
        for item in chunk.split(","):
            norm = normalize_repo_path(item)
            if _is_plausible_repo_path(norm):
                found.add(norm)

    # Fallback: pick up explicit repo-relative paths inside brace-rename or plain single-line stats
    if not found and "=>" in raw:
        for tok in raw.split():
            if "=>" in tok or "/" in tok:
                found.update(_expand_rename_token(tok))

    return found


def _canon_for_overlap(path: str) -> str:
    norm = normalize_repo_path(path).lower()
    return norm.rstrip("/")


def scopes_overlap(scope_a: Iterable[str], scope_b: Iterable[str]) -> bool:
    """Return True if two file scopes share any exact path or directory-prefix containment."""
    norm_a = [_canon_for_overlap(p) for p in scope_a if _canon_for_overlap(p)]
    norm_b = [_canon_for_overlap(p) for p in scope_b if _canon_for_overlap(p)]
    if not norm_a or not norm_b:
        return False
    set_b = set(norm_b)
    for a in norm_a:
        if a in set_b:
            return True
        a_dir = f"{a}/"
        for b in norm_b:
            if b.startswith(a_dir) or a.startswith(f"{b}/"):
                return True
    return False


def _is_safe_scope(files: Sequence[str]) -> tuple[bool, str]:
    """Validate that `files_in_scope` is non-empty and never touches Root-of-Trust, secrets, data/, or overlay.py."""
    cleaned = [normalize_repo_path(f) for f in files if normalize_repo_path(f)]
    if not cleaned:
        return False, "empty_files_in_scope"
    for rel in cleaned:
        low = rel.lower()
        if is_forbidden_secret_path(rel):
            return False, f"forbidden_secret_path:{rel}"
        if is_protected_safety_path(rel):
            return False, f"protected_safety_path:{rel}"
        if low == "data" or low.startswith("data/"):
            return False, f"runtime_data_path:{rel}"
        if low == "ui/overlay.py":
            return False, f"overlay_restricted:{rel}"
    return True, "ok"


def _classify_domain(
    files: Sequence[str],
    title: str = "",
    explicit: str = "",
) -> str:
    dom = str(explicit or "").strip().lower()
    if dom in VALID_DOMAINS:
        return dom
    for f in files:
        fl = normalize_repo_path(f).lower()
        if any(m in fl for m in _CELESTIA_MARKERS):
            return "celestia"
    tl = str(title or "").lower()
    if any(m in tl for m in _CELESTIA_TITLE_MARKERS):
        return "celestia"
    return "kiri_core"


def _slugify(raw: str, max_len: int = 44) -> str:
    s = _SLUG_CLEAN_RE.sub("-", str(raw or "").strip().lower()).strip("-")
    if not s:
        s = "upgrade-candidate"
    return s[:max_len].strip("-") or "upgrade-candidate"


def _significant_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(str(text or "").lower())
        if tok not in _STOPWORDS and not tok.isdigit()
    }


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / float(union)


def _clamp_priority(raw: Any, default: int = 7) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(1, min(10, val))


@dataclass(frozen=True, slots=True)
class BlueprintCandidate:
    """Structured next-stage RSI blueprint candidate emitted by `HorizonScanner`."""

    slug: str
    domain: str
    priority: int
    title: str
    problem_statement: str
    user_value: str
    proposed_architecture: str
    files_in_scope: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    touches_overlay: bool = False
    source_signals: tuple[str, ...] = ()
    gap_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "domain": self.domain,
            "priority": int(self.priority),
            "title": self.title,
            "problem_statement": self.problem_statement,
            "user_value": self.user_value,
            "proposed_architecture": self.proposed_architecture,
            "files_in_scope": list(self.files_in_scope),
            "acceptance_criteria": list(self.acceptance_criteria),
            "touches_overlay": bool(self.touches_overlay),
            "source_signals": list(self.source_signals),
            "gap_score": round(float(self.gap_score), 3),
        }

    def to_rsi_proposal(self) -> Any:
        from core.rsi.analyzer import RSIProposal

        return RSIProposal.from_mapping(self.to_dict())


@dataclass(frozen=True, slots=True)
class ScanReport:
    """Full diagnostic report from a HorizonScanner pass."""

    candidates: tuple[BlueprintCandidate, ...]
    rejected: tuple[dict[str, Any], ...]
    excluded_files_pile: tuple[str, ...]
    excluded_files_merged: tuple[str, ...]
    signals_analyzed: dict[str, int]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates": [c.to_dict() for c in self.candidates],
            "rejected": list(self.rejected),
            "excluded_files_pile": list(self.excluded_files_pile),
            "excluded_files_merged": list(self.excluded_files_merged),
            "signals_analyzed": dict(self.signals_analyzed),
            "generated_at": self.generated_at,
        }


# Real repository subsystem catalog — every primary module exists under `core/`.
SUBSYSTEM_CATALOG: tuple[dict[str, Any], ...] = (
    # --- Celestia Domain (15 subsystems) ---
    {
        "key": "celestia_reasoner",
        "primary_file": "core/celestia_reasoner.py",
        "slug": "celestia-tot-evidence-cache",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("tot", "tree of thought", "branch", "reasoner", "reasoning", "verification", "best-of-n"),
        "title": "Add Tree-of-Thought Branch Evidence Caching and Pruning Telemetry",
        "problem_statement": "Repeated Celestia Tree-of-Thought evaluations recompute equivalent branch scores without tracking pruned-branch hit rates.",
        "user_value": "Cuts reasoning latency and exposes which branch heuristics yield verified answers.",
        "proposed_architecture": "Add deterministic branch-signature cache and pruning telemetry counters in core/celestia_reasoner.py with focused unit tests.",
        "files_in_scope": ("core/celestia_reasoner.py", "tests/test_celestia_tot_evidence_cache.py"),
        "acceptance_criteria": (
            "Equivalent branch probes reuse cached evaluation results deterministically",
            "Pruning telemetry reports hit_count and pruned_branches without background polling",
            "pytest tests/test_celestia_tot_evidence_cache.py passes",
        ),
    },
    {
        "key": "celestia_arena",
        "primary_file": "core/celestia_arena.py",
        "slug": "arena-regression-replay-matrix",
        "domain": "celestia",
        "base_priority": 9,
        "keywords": ("arena", "red team", "blue team", "adversarial", "vulnerable", "probe", "stress test"),
        "title": "Add Adversarial Arena Vulnerability Replay Matrix and Severity Scoring",
        "problem_statement": "Arena probes record isolated verdicts without cross-run regression replay or structured severity ranking for recurring vulnerabilities.",
        "user_value": "Turns Red/Blue Arena findings into prioritized, replayable regression benchmarks.",
        "proposed_architecture": "Add replay_matrix() and severity scoring helpers in core/celestia_arena.py with deterministic tests using synthetic probe fixtures.",
        "files_in_scope": ("core/celestia_arena.py", "tests/test_arena_regression_replay_matrix.py"),
        "acceptance_criteria": (
            "Arena ranks recurring VULNERABLE targets by severity and frequency",
            "Replay matrix compares prior vs current verdicts deterministically",
            "pytest tests/test_arena_regression_replay_matrix.py passes",
        ),
    },
    {
        "key": "celestia_parliament",
        "primary_file": "core/celestia_parliament.py",
        "slug": "parliament-bill-impact-simulator",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("parliament", "bill", "statute", "veto", "assent", "law", "legislative", "quorum", "rebel"),
        "title": "Add Parliamentary Bill Impact Forecast and Conflict Detector",
        "problem_statement": "Proposed Celestia bills are voted on without pre-vote conflict detection against active statutes or projected Shade sentiment impact.",
        "user_value": "Improves Celestia governance coherence by surfacing statutory conflicts before enactment.",
        "proposed_architecture": "Add detect_bill_conflicts() and preview_vote_impact() in core/celestia_parliament.py with unit tests covering conflicting statutes.",
        "files_in_scope": ("core/celestia_parliament.py", "tests/test_parliament_bill_impact_simulator.py"),
        "acceptance_criteria": (
            "Conflicting active statutes are flagged with matched policy terms",
            "Pre-vote impact summary estimates affected Shades deterministically",
            "pytest tests/test_parliament_bill_impact_simulator.py passes",
        ),
    },
    {
        "key": "celestia_jobs",
        "primary_file": "core/celestia_jobs.py",
        "slug": "celestia-job-latency-slo-tracker",
        "domain": "celestia",
        "base_priority": 7,
        "keywords": ("job", "jobs", "stream", "streaming", "cancel", "cancellation", "timeout", "ceiling", "latency"),
        "title": "Add Celestia Job Latency Percentiles and Timeout Budget Diagnostics",
        "problem_statement": "CelestiaJobRegistry enforces static ceilings per kind but exposes no per-kind duration percentiles or near-timeout warnings.",
        "user_value": "Highlights slow Celestia job classes early before user-facing requests time out.",
        "proposed_architecture": "Track bounded rolling durations per job kind inside core/celestia_jobs.py and return p50/p95/timeout_rate from get_diagnostics().",
        "files_in_scope": ("core/celestia_jobs.py", "tests/test_celestia_job_latency_slo_tracker.py"),
        "acceptance_criteria": (
            "Bounded duration history computes deterministic p50 and p95 per job kind",
            "Zero idle CPU overhead and zero background timers introduced",
            "pytest tests/test_celestia_job_latency_slo_tracker.py passes",
        ),
    },
    {
        "key": "celestia_autonomy",
        "primary_file": "core/celestia_autonomy.py",
        "slug": "blackboard-staleness-decay-triage",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("autonomy", "blackboard", "handoff", "directive", "warning", "stale", "triage", "escalation"),
        "title": "Add Blackboard Staleness Decay and Priority Escalation Triage",
        "problem_statement": "Open Celestia Blackboard items can linger at fixed priority without age-weighted triage or automatic grouping of related handoffs.",
        "user_value": "Keeps Celestia autonomy focused on the highest-leverage unresolved directives.",
        "proposed_architecture": "Add triage_open_items() in core/celestia_autonomy.py computing effective priority with age/target clustering and deterministic tests.",
        "files_in_scope": ("core/celestia_autonomy.py", "tests/test_blackboard_staleness_decay_triage.py"),
        "acceptance_criteria": (
            "Open directives rank deterministically by severity, age, and target clustering",
            "Informational receipts remain excluded from escalation",
            "pytest tests/test_blackboard_staleness_decay_triage.py passes",
        ),
    },
    {
        "key": "shade_conclave",
        "primary_file": "core/shade_conclave.py",
        "slug": "conclave-alliance-momentum-index",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("conclave", "meeting", "debate", "alliance", "coalition", "betrayal", "consensus", "chronicle"),
        "title": "Add Cross-Conclave Alliance Momentum and Consensus Index",
        "problem_statement": "Shade Conclave archives record isolated debates without summarizing multi-session alignment shifts or recurring coalition pairs.",
        "user_value": "Deepens Celestia emergent continuity across conclaves and gives clearer political diagnostics.",
        "proposed_architecture": "Add compute_alliance_index() in core/shade_conclave.py over archived conclaves with deterministic pairwise alignment scores.",
        "files_in_scope": ("core/shade_conclave.py", "tests/test_conclave_alliance_momentum_index.py"),
        "acceptance_criteria": (
            "Pairwise alignment scores summarize repeated agreement/opposition across meetings",
            "Handles empty archives cleanly with zero LLM calls",
            "pytest tests/test_conclave_alliance_momentum_index.py passes",
        ),
    },
    {
        "key": "shades",
        "primary_file": "core/shades.py",
        "slug": "shade-domain-readiness-matrix",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("shade", "shades", "logos", "asmoday", "istaroth", "naberius", "ronova", "gremory", "loyalty", "resentment"),
        "title": "Add Shade Domain Readiness Matrix and Delegation Scoring",
        "problem_statement": "Task routing across the Five Living Shades relies on keyword rules without a structured readiness score combining status, fatigue, and recent success.",
        "user_value": "Improves autonomous Shade delegation accuracy and avoids routing critical work to strained Shades.",
        "proposed_architecture": "Add compute_readiness_matrix() in core/shades.py producing deterministic per-Shade routing scores without altering STATIC_SYSTEM_PROMPT.",
        "files_in_scope": ("core/shades.py", "tests/test_shade_domain_readiness_matrix.py"),
        "acceptance_criteria": (
            "Readiness scores penalize censured or high-resentment Shades deterministically",
            "Politics-exempt Grand Architect retains full routing eligibility",
            "pytest tests/test_shade_domain_readiness_matrix.py passes",
        ),
    },
    {
        "key": "ouroboros",
        "primary_file": "core/ouroboros.py",
        "slug": "ouroboros-cycle-yield-analytics",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("ouroboros", "darwinian", "cycle", "metabolism", "evolution", "yield", "fitness"),
        "title": "Add Ouroboros Cycle Yield Analytics and Stagnation Detector",
        "problem_statement": "Ouroboros cycles execute sequentially without quantifying per-cycle capability delta or detecting plateauing evolution streaks.",
        "user_value": "Signals early when autonomous evolution needs fresh horizon inputs instead of repeating low-yield loops.",
        "proposed_architecture": "Add summarize_cycle_yield() and detect_stagnation() in core/ouroboros.py with deterministic tests over fixture cycle histories.",
        "files_in_scope": ("core/ouroboros.py", "tests/test_ouroboros_cycle_yield_analytics.py"),
        "acceptance_criteria": (
            "Stagnation detector flags consecutive zero-delta cycles cleanly",
            "Yield summary aggregates accepted improvements and elapsed duration",
            "pytest tests/test_ouroboros_cycle_yield_analytics.py passes",
        ),
    },
    {
        "key": "prompt_evolver",
        "primary_file": "core/prompt_evolver.py",
        "slug": "evolver-ab-regression-guard",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("evolver", "prompt evolution", "champion", "mutation", "lineage", "generation", "rubric"),
        "title": "Add Prompt Evolver Champion Regression Guard and Lineage Diffing",
        "problem_statement": "Prompt Evolver promotes new champions without structured lineage diffs or automated rollback thresholds against prior domain champions.",
        "user_value": "Prevents silent quality regressions while preserving interpretable prompt evolution history.",
        "proposed_architecture": "Add diff_lineage() and check_promotion_margin() helpers in core/prompt_evolver.py with unit tests covering regression rejection.",
        "files_in_scope": ("core/prompt_evolver.py", "tests/test_evolver_ab_regression_guard.py"),
        "acceptance_criteria": (
            "Promotions failing minimum score margin are rejected with explicit reason",
            "Lineage diff summarizes changed instructions between generations",
            "pytest tests/test_evolver_ab_regression_guard.py passes",
        ),
    },
    {
        "key": "immune_system",
        "primary_file": "core/immune_system.py",
        "slug": "immune-failure-cluster-correlator",
        "domain": "celestia",
        "base_priority": 9,
        "keywords": ("immune", "failure", "failures", "tool failure", "crash", "traceback", "exception", "error", "incident", "healing"),
        "title": "Add Immune System Runtime Failure Clustering and Root-Cause Digest",
        "problem_statement": "Repeated runtime tool failures appear as separate events rather than clustered failure signatures ranked by blast radius and recurrence.",
        "user_value": "Accelerates self-diagnosis by turning noisy 7-day tool failures into ranked root-cause clusters.",
        "proposed_architecture": "Add cluster_failures() and build_incident_digest() in core/immune_system.py with deterministic tests over synthetic failure logs.",
        "files_in_scope": ("core/immune_system.py", "tests/test_immune_failure_cluster_correlator.py"),
        "acceptance_criteria": (
            "Equivalent tool tracebacks group into a single signature cluster with count",
            "Digest orders clusters by recurrence and recency deterministically",
            "pytest tests/test_immune_failure_cluster_correlator.py passes",
        ),
    },
    {
        "key": "governor",
        "primary_file": "core/governor.py",
        "slug": "governor-adaptive-budget-forecast",
        "domain": "celestia",
        "base_priority": 7,
        "keywords": ("governor", "compute", "budget", "quota", "throttle", "rate limit", "exhaustion", "burn rate"),
        "title": "Add Compute Governor Burn-Rate Forecast and Exhaustion Alerts",
        "problem_statement": "Compute Governor reacts to threshold crossings without projecting remaining runway from current hourly token burn rate.",
        "user_value": "Prevents unexpected mid-session throttling by giving early runway warnings.",
        "proposed_architecture": "Add forecast_budget_runway() in core/governor.py using deterministic sliding-window consumption rates and unit tests.",
        "files_in_scope": ("core/governor.py", "tests/test_governor_adaptive_budget_forecast.py"),
        "acceptance_criteria": (
            "Forecast reports remaining_minutes and projected_exhaustion deterministically",
            "Zero background polling threads added",
            "pytest tests/test_governor_adaptive_budget_forecast.py passes",
        ),
    },
    {
        "key": "sentinel",
        "primary_file": "core/sentinel.py",
        "slug": "sentinel-capability-drift-benchmark",
        "domain": "celestia",
        "base_priority": 7,
        "keywords": ("sentinel", "drift", "benchmark", "eval", "regression", "probe", "capability health"),
        "title": "Add Capability Sentinel Drift Detection and Baseline Comparison",
        "problem_statement": "Capability Sentinel stores run snapshots without deterministic drift comparison against rolling historical baselines.",
        "user_value": "Catches gradual capability degradation across upgrades before users notice.",
        "proposed_architecture": "Add compare_against_baseline() and detect_drift() in core/sentinel.py with unit tests covering regression and recovery scenarios.",
        "files_in_scope": ("core/sentinel.py", "tests/test_sentinel_capability_drift_benchmark.py"),
        "acceptance_criteria": (
            "Detects statistically meaningful drops relative to rolling baseline scores",
            "Handles insufficient history gracefully without false alarms",
            "pytest tests/test_sentinel_capability_drift_benchmark.py passes",
        ),
    },
    {
        "key": "token_optimizer",
        "primary_file": "core/token_optimizer.py",
        "slug": "token-optimizer-savings-attribution",
        "domain": "celestia",
        "base_priority": 8,
        "keywords": ("token", "tokens", "savings", "compression", "routing", "schema pruning", "cost", "context window"),
        "title": "Add Token Optimizer Per-Route Savings Attribution and Waste Report",
        "problem_statement": "Token Optimizer aggregates total savings without breaking down savings per strategy/lane or identifying high-waste tool schemas.",
        "user_value": "Focuses prompt/schema tuning on the highest-cost routes with measurable token savings.",
        "proposed_architecture": "Add build_savings_attribution() and rank_heavy_schemas() in core/token_optimizer.py with deterministic tests.",
        "files_in_scope": ("core/token_optimizer.py", "tests/test_token_optimizer_savings_attribution.py"),
        "acceptance_criteria": (
            "Reports per-lane saved tokens and schema weight rankings accurately",
            "Preserves byte-identical STATIC_SYSTEM_PROMPT prefix caching",
            "pytest tests/test_token_optimizer_savings_attribution.py passes",
        ),
    },
    {
        "key": "council",
        "primary_file": "core/council.py",
        "slug": "council-dissent-confidence-weighting",
        "domain": "celestia",
        "base_priority": 7,
        "keywords": ("council", "deliberate", "deliberation", "consensus", "dissent", "vote", "three-seat"),
        "title": "Add Cognitive Council Dissent Tracking and Confidence-Weighted Synthesis",
        "problem_statement": "Three-seat Council deliberations collapse diverging views without preserving dissent rationale or weighting seats by stated evidence confidence.",
        "user_value": "Improves architectural decision quality by surfacing high-confidence minority warnings.",
        "proposed_architecture": "Add extract_dissent_points() and weight_seat_positions() in core/council.py with deterministic unit tests.",
        "files_in_scope": ("core/council.py", "tests/test_council_dissent_confidence_weighting.py"),
        "acceptance_criteria": (
            "Minority positions above confidence threshold are preserved explicitly",
            "Weighted consensus handles ties deterministically",
            "pytest tests/test_council_dissent_confidence_weighting.py passes",
        ),
    },
    {
        "key": "ledger_audit",
        "primary_file": "core/ledger_audit.py",
        "slug": "ledger-audit-anomaly-correlator",
        "domain": "celestia",
        "base_priority": 7,
        "keywords": ("ledger", "audit", "anomaly", "integrity", "receipt", "drift", "tamper"),
        "title": "Add Ledger Audit Cross-Entry Anomaly Correlation and Summary Export",
        "problem_statement": "Ledger audits inspect single records without correlating burst anomalies across consecutive windows or exporting structured findings.",
        "user_value": "Speeds up incident forensics and verifies Celestia state integrity cleanly.",
        "proposed_architecture": "Add correlate_anomalies() and export_audit_summary() helpers in core/ledger_audit.py with unit tests.",
        "files_in_scope": ("core/ledger_audit.py", "tests/test_ledger_audit_anomaly_correlator.py"),
        "acceptance_criteria": (
            "Burst anomalies in consecutive windows collapse into correlated summaries",
            "Exported JSON summary matches deterministic schema",
            "pytest tests/test_ledger_audit_anomaly_correlator.py passes",
        ),
    },
    # --- Kiri Core Domain (8 subsystems) ---
    {
        "key": "user_twin",
        "primary_file": "core/user_twin.py",
        "slug": "user-twin-rule-distillation",
        "domain": "kiri_core",
        "base_priority": 9,
        "keywords": ("user twin", "behavioral", "rule", "rules", "survival", "correction", "friction", "personalize", "preference"),
        "title": "Add User Twin Feedback-to-Rule Distillation and Friction Diagnostics",
        "problem_statement": "User Twin tracks clean wins and corrections but lacks deterministic rule distillation from repeated feedback patterns when rule count or survival rate lags.",
        "user_value": "Raises first-shot answer survival rate by turning repeated corrections into concrete preference rules.",
        "proposed_architecture": "Add distill_feedback_patterns() and diagnose_friction_buckets() in core/user_twin.py with focused unit tests.",
        "files_in_scope": ("core/user_twin.py", "tests/test_user_twin_rule_distillation.py"),
        "acceptance_criteria": (
            "Recurring correction patterns synthesize candidate behavioral rules deterministically",
            "Friction diagnostics rank categories by correction ratio",
            "pytest tests/test_user_twin_rule_distillation.py passes",
        ),
    },
    {
        "key": "indexer",
        "primary_file": "core/indexer.py",
        "slug": "rag-incremental-coverage-diagnostics",
        "domain": "kiri_core",
        "base_priority": 9,
        "keywords": ("rag", "index", "indexer", "chunk", "chunks", "embedding", "retrieval", "semantic", "self-rag", "codebase"),
        "title": "Add Knowledge RAG Coverage Diagnostics and Stale-Chunk Detection",
        "problem_statement": "When Self-RAG chunk counts drop to zero or go stale, there is no deterministic coverage report pinpointing unindexed directories or drifted file hashes.",
        "user_value": "Restores fast, accurate @codebase retrieval by highlighting exact indexing gaps.",
        "proposed_architecture": "Add compute_coverage_report() and detect_stale_files() in core/indexer.py with unit tests over temporary workspace trees.",
        "files_in_scope": ("core/indexer.py", "tests/test_rag_incremental_coverage_diagnostics.py"),
        "acceptance_criteria": (
            "Reports unindexed source counts and changed-mtime stale files accurately",
            "Runs read-only with zero background file-watcher polling",
            "pytest tests/test_rag_incremental_coverage_diagnostics.py passes",
        ),
    },
    {
        "key": "steward",
        "primary_file": "core/steward.py",
        "slug": "steward-ambient-reflex-catalog",
        "domain": "kiri_core",
        "base_priority": 8,
        "keywords": ("steward", "proactive", "ambient", "reflex", "handled", "workspace sync", "triage", "downloads", "medic"),
        "title": "Add Steward Ambient Reflex Confidence Scoring and Quiet-Hours Gating",
        "problem_statement": "Steward handles few proactive OS actions when confidence thresholds and quiet-hours rules lack deterministic reflex ranking.",
        "user_value": "Expands useful low-noise Steward coverage while reducing dismissed interruptions.",
        "proposed_architecture": "Add score_reflex_candidates() and is_quiet_window() helpers in core/steward.py with focused unit tests.",
        "files_in_scope": ("core/steward.py", "tests/test_steward_ambient_reflex_catalog.py"),
        "acceptance_criteria": (
            "Reflex scoring boosts approved action kinds and suppresses dismissed patterns",
            "Quiet-hours gate defers non-critical proposals deterministically",
            "pytest tests/test_steward_ambient_reflex_catalog.py passes",
        ),
    },
    {
        "key": "learning",
        "primary_file": "core/learning.py",
        "slug": "experience-graph-decay-ranking",
        "domain": "kiri_core",
        "base_priority": 7,
        "keywords": ("learning", "experience", "learned fix", "fix", "graph", "recency", "ranking"),
        "title": "Add Experience Graph Recency Decay and Fix Verification Scoring",
        "problem_statement": "Older fixes in ExperienceEngine compete equally with recently verified fixes without recency-weighted confidence scoring.",
        "user_value": "Surfaces fresher, higher-success learned fixes first during live debugging.",
        "proposed_architecture": "Add score_fix_confidence() combining success_count and exponential age decay in core/learning.py with deterministic unit tests.",
        "files_in_scope": ("core/learning.py", "tests/test_experience_graph_decay_ranking.py"),
        "acceptance_criteria": (
            "Recent verified fixes outrank stale equal-count entries",
            "Deterministic scoring with explicit now_utc injection in tests",
            "pytest tests/test_experience_graph_decay_ranking.py passes",
        ),
    },
    {
        "key": "missions",
        "primary_file": "core/missions.py",
        "slug": "missions-finding-dedupe-rollup",
        "domain": "kiri_core",
        "base_priority": 7,
        "keywords": ("mission", "missions", "finding", "findings", "urgency", "rollup", "acknowledge"),
        "title": "Add Mission Finding Deduplication and Actionable Rollup Summary",
        "problem_statement": "Repeated autonomous mission checks can emit duplicate unacknowledged findings that obscure genuinely new actionable alerts.",
        "user_value": "Cuts alert fatigue and surfaces distinct actionable mission findings cleanly.",
        "proposed_architecture": "Add deduplicate_findings() and build_actionable_rollup() in core/missions.py with deterministic unit tests.",
        "files_in_scope": ("core/missions.py", "tests/test_missions_finding_dedupe_rollup.py"),
        "acceptance_criteria": (
            "Equivalent unacknowledged findings collapse with accurate occurrence counts",
            "Actionable urgency findings always sort ahead of informational entries",
            "pytest tests/test_missions_finding_dedupe_rollup.py passes",
        ),
    },
    {
        "key": "recall",
        "primary_file": "core/recall.py",
        "slug": "recall-error-burst-summarizer",
        "domain": "kiri_core",
        "base_priority": 7,
        "keywords": ("recall", "temporal", "timeline", "snapshot", "terminal", "browser", "ocr", "history"),
        "title": "Add Temporal Recall Error-Burst Summarizer and Context Windowing",
        "problem_statement": "Dense terminal/browser recall captures inflate downstream foresight and chat prompts instead of collapsing adjacent error bursts into compact summaries.",
        "user_value": "Delivers sharper temporal context in fewer tokens with faster local synthesis.",
        "proposed_architecture": "Add summarize_error_bursts() and select_context_window() in core/recall.py with deterministic unit tests.",
        "files_in_scope": ("core/recall.py", "tests/test_recall_error_burst_summarizer.py"),
        "acceptance_criteria": (
            "Adjacent repeated terminal errors collapse into one burst summary with count",
            "Context window respects explicit token/character budgets",
            "pytest tests/test_recall_error_burst_summarizer.py passes",
        ),
    },
    {
        "key": "router_intel",
        "primary_file": "core/router_intel.py",
        "slug": "router-intel-latency-cost-frontier",
        "domain": "kiri_core",
        "base_priority": 7,
        "keywords": ("router", "routing", "telemetry", "provider", "model", "pareto", "frontier", "cost"),
        "title": "Add Routing Telemetry Latency-vs-Quality Pareto Frontier Analyzer",
        "problem_statement": "Routing telemetry stores raw turn records without computing which provider/model routes sit on the Pareto-optimal latency/success frontier.",
        "user_value": "Guides smarter automatic model routing with data-backed speed and reliability tradeoffs.",
        "proposed_architecture": "Add compute_pareto_frontier() in core/router_intel.py over telemetry rows with unit tests for dominated vs frontier routes.",
        "files_in_scope": ("core/router_intel.py", "tests/test_router_intel_latency_cost_frontier.py"),
        "acceptance_criteria": (
            "Dominated routes are identified deterministically relative to frontier models",
            "Handles sparse telemetry without divide-by-zero errors",
            "pytest tests/test_router_intel_latency_cost_frontier.py passes",
        ),
    },
    {
        "key": "planner",
        "primary_file": "core/planner.py",
        "slug": "planner-critical-path-estimator",
        "domain": "kiri_core",
        "base_priority": 7,
        "keywords": ("planner", "goal", "plan", "dependency", "milestone", "critical path", "dag"),
        "title": "Add Goal Planner Dependency Critical-Path Estimator and Cycle Check",
        "problem_statement": "Multi-step goal plans track tasks sequentially without computing dependency critical paths or detecting blocked cyclic sub-goals.",
        "user_value": "Improves autonomous plan execution order and prevents stalled goal DAGs.",
        "proposed_architecture": "Add compute_critical_path() and detect_plan_cycles() in core/planner.py with deterministic unit tests.",
        "files_in_scope": ("core/planner.py", "tests/test_planner_critical_path_estimator.py"),
        "acceptance_criteria": (
            "Critical path identifies longest blocking step chain deterministically",
            "Cyclic dependencies are detected and returned cleanly",
            "pytest tests/test_planner_critical_path_estimator.py passes",
        ),
    },
)

_CATALOG_BY_KEY: dict[str, dict[str, Any]] = {entry["key"]: entry for entry in SUBSYSTEM_CATALOG}
_CATALOG_BY_FILE: dict[str, dict[str, Any]] = {
    normalize_repo_path(entry["primary_file"]).lower(): entry for entry in SUBSYSTEM_CATALOG
}

# Maps a recently merged module to downstream next-stage modules it enables.
NEXT_STAGE_GRAPH: dict[str, tuple[tuple[str, str], ...]] = {
    "core/foresight.py": (
        ("core/celestia_autonomy.py", "wires new foresight signals into autonomous Blackboard triage"),
        ("core/steward.py", "connects horizon foresight signals into proactive ambient reflexes"),
    ),
    "core/foresight_scanner.py": (
        ("core/ouroboros.py", "feeds horizon scanner yield diagnostics into Ouroboros evolution cycles"),
        ("core/celestia_autonomy.py", "prioritizes scanned upgrade opportunities inside Blackboard triage"),
    ),
    "core/shades.py": (
        ("core/shade_conclave.py", "tracks multi-session alliance momentum on top of updated Shade state"),
        ("core/celestia_parliament.py", "models statutory vote impact using updated Shade dynamics"),
    ),
    "core/shade_conclave.py": (
        ("core/celestia_parliament.py", "translates conclave coalition shifts into pre-vote conflict checks"),
        ("core/celestia_autonomy.py", "routes unresolved conclave handoffs through staleness decay triage"),
    ),
    "core/celestia_arena.py": (
        ("core/immune_system.py", "correlates Arena probe failures with runtime incident clusters"),
        ("core/sentinel.py", "tracks Arena security verdicts as baseline drift benchmarks"),
    ),
    "core/celestia_reasoner.py": (
        ("core/council.py", "combines Tree-of-Thought branch evidence with dissenting seat weights"),
        ("core/celestia_jobs.py", "instruments reasoning job duration percentiles and timeout budgets"),
    ),
    "core/celestia_parliament.py": (
        ("core/ledger_audit.py", "audits enacted statutory transitions for cross-window anomalies"),
        ("core/shades.py", "reflects statutory impacts inside Shade domain readiness scoring"),
    ),
    "core/celestia_autonomy.py": (
        ("core/ouroboros.py", "measures autonomy directive throughput in Ouroboros cycle yield"),
        ("core/governor.py", "projects token runway under autonomous Blackboard escalation rates"),
    ),
    "core/ouroboros.py": (
        ("core/sentinel.py", "verifies Ouroboros cycle deltas against capability drift baselines"),
        ("core/prompt_evolver.py", "adds regression guards to prompt promotions triggered by Ouroboros"),
    ),
    "core/prompt_evolver.py": (
        ("core/token_optimizer.py", "attributes token savings across evolved prompt generations"),
        ("core/sentinel.py", "monitors evolved champion prompts for silent capability drift"),
    ),
    "core/immune_system.py": (
        ("core/learning.py", "ranks resolved immune fixes with recency-weighted confidence"),
        ("core/sentinel.py", "turns clustered incident signatures into drift probes"),
    ),
    "core/governor.py": (
        ("core/token_optimizer.py", "aligns per-route savings attribution with Governor runway alerts"),
        ("core/router_intel.py", "steers route selection onto the latency-vs-quality Pareto frontier"),
    ),
    "core/sentinel.py": (
        ("core/celestia_arena.py", "replays drifted capabilities inside the adversarial Arena matrix"),
        ("core/ouroboros.py", "halts plateauing evolution cycles when drift benchmarks stall"),
    ),
    "core/token_optimizer.py": (
        ("core/router_intel.py", "combines route token savings with latency/success Pareto scoring"),
        ("core/governor.py", "improves budget runway forecasts from per-route token attribution"),
    ),
    "core/user_twin.py": (
        ("core/steward.py", "personalizes proactive ambient reflex scoring from User Twin rules"),
        ("core/prompt_evolver.py", "guards prompt promotions against User Twin friction regressions"),
    ),
    "core/indexer.py": (
        ("core/recall.py", "compacts temporal recall bursts for cleaner hybrid RAG context"),
        ("core/user_twin.py", "distills codebase interaction preferences alongside RAG coverage"),
    ),
    "core/steward.py": (
        ("core/user_twin.py", "converts Steward approval/dismissal streaks into behavioral rules"),
        ("core/missions.py", "deduplicates proactive mission alerts feeding Steward reflexes"),
    ),
    "core/learning.py": (
        ("core/immune_system.py", "correlates recurring runtime failures against decayed learned fixes"),
        ("core/recall.py", "links terminal error bursts directly to highest-confidence fixes"),
    ),
    "core/missions.py": (
        ("core/planner.py", "schedules deduplicated mission actions on dependency critical paths"),
        ("core/steward.py", "scores mission follow-ups via ambient reflex confidence"),
    ),
    "core/recall.py": (
        ("core/learning.py", "updates experience fix rankings from summarized error bursts"),
        ("core/indexer.py", "surfaces stale workspace files mentioned in recent recall windows"),
    ),
    "core/router_intel.py": (
        ("core/token_optimizer.py", "quantifies token savings across Pareto-frontier model routes"),
        ("core/governor.py", "incorporates route cost efficiency into runway forecasts"),
    ),
    "core/planner.py": (
        ("core/celestia_jobs.py", "tracks per-step latency percentiles for critical-path milestones"),
        ("core/missions.py", "rolls up blocked critical-path tasks into actionable findings"),
    ),
    "core/council.py": (
        ("core/celestia_reasoner.py", "caches Tree-of-Thought branch evidence backing council dissent"),
        ("core/shade_conclave.py", "persists cross-session alliance momentum from council consensus"),
    ),
    "core/ledger_audit.py": (
        ("core/immune_system.py", "routes correlated ledger anomalies into failure cluster digests"),
        ("core/sentinel.py", "tracks ledger integrity scores inside drift baseline checks"),
    ),
}


def _extract_paths_from_mapping(item: Mapping[str, Any], *, include_diffs: bool) -> set[str]:
    paths: set[str] = set()
    for key in ("files", "files_in_scope", "suggested_files", "changed_files"):
        raw = item.get(key)
        if isinstance(raw, (list, tuple, set)):
            for p in raw:
                norm = normalize_repo_path(str(p))
                if norm:
                    paths.add(norm)
    ev = item.get("evidence")
    if isinstance(ev, Mapping):
        bp = ev.get("blueprint")
        if isinstance(bp, Mapping):
            paths.update(_extract_paths_from_mapping(bp, include_diffs=False))
    if include_diffs:
        for dkey in ("diff_stat", "diff"):
            raw_diff = item.get(dkey)
            if raw_diff:
                paths.update(extract_diff_paths(str(raw_diff)))
        prop = item.get("proposal")
        if isinstance(prop, Mapping):
            paths.update(_extract_paths_from_mapping(prop, include_diffs=False))
        raw_pj = item.get("proposal_json")
        if isinstance(raw_pj, str) and raw_pj.strip():
            try:
                parsed = json.loads(raw_pj)
                if isinstance(parsed, Mapping):
                    paths.update(_extract_paths_from_mapping(parsed, include_diffs=False))
            except Exception:
                pass
    return paths


def _parse_blackboard_entry(entry: Any) -> dict[str, Any] | None:
    if isinstance(entry, Mapping):
        status = str(entry.get("status") or "open").strip().lower()
        if status in ("resolved", "dismissed", "closed", "done"):
            return None
        title = str(entry.get("title") or "").strip()
        body = str(entry.get("body") or "").strip()
        if not title and not body:
            return None
        return {
            "id": str(entry.get("id") or "").strip(),
            "kind": str(entry.get("kind") or "finding").strip().lower(),
            "priority": str(entry.get("priority") or "normal").strip().lower(),
            "title": sanitize_rsi_text(title or body, max_len=160, single_line=True),
            "body": sanitize_rsi_text(body, max_len=360, single_line=True),
            "target_shade_id": str(entry.get("target_shade_id") or "").strip().lower(),
        }
    raw = str(entry or "").strip()
    if not raw:
        return None
    m = _BB_STRING_RE.match(raw)
    if m:
        return {
            "id": str(m.group("id") or "").strip(),
            "kind": str(m.group("kind") or "finding").strip().lower(),
            "priority": str(m.group("prio") or "normal").strip().lower(),
            "title": sanitize_rsi_text(m.group("title") or raw, max_len=160, single_line=True),
            "body": "",
            "target_shade_id": "",
        }
    return {
        "id": "",
        "kind": "finding",
        "priority": "normal",
        "title": sanitize_rsi_text(raw, max_len=160, single_line=True),
        "body": "",
        "target_shade_id": "",
    }


def _match_catalog_entry(text: str) -> dict[str, Any] | None:
    """Match free text to the best catalog subsystem using explicit repo path or keyword overlap."""
    raw = str(text or "")
    if not raw.strip():
        return None
    for m in _REPO_PATH_REF_RE.finditer(raw):
        norm = normalize_repo_path(m.group(1)).lower()
        if norm in _CATALOG_BY_FILE:
            return _CATALOG_BY_FILE[norm]
    low = raw.lower()
    best: dict[str, Any] | None = None
    best_score = 0
    for entry in SUBSYSTEM_CATALOG:
        score = 0
        for kw in entry["keywords"]:
            if kw in low:
                # Longer specific phrases earn higher weight
                score += 2 if " " in kw or len(kw) >= 7 else 1
        if score > best_score:
            best_score = score
            best = entry
    return best if best_score > 0 else None


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def _read_memory_db_readonly(db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read recent merged rsi_runs and active rsi_backlog rows via SQLite read-only URI (never creates DB)."""
    if not db_path.is_file():
        return [], []
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        merged_runs: list[dict[str, Any]] = []
        if "rsi_runs" in tables:
            rows = conn.execute(
                """
                SELECT id, slug, title, diff_stat, proposal_json
                FROM rsi_runs
                WHERE status = 'merged'
                ORDER BY id DESC
                LIMIT 12
                """
            ).fetchall()
            for r in rows:
                merged_runs.append(
                    {
                        "id": int(r["id"]),
                        "slug": str(r["slug"] or ""),
                        "title": sanitize_rsi_text(r["title"] or "", max_len=140, single_line=True),
                        "diff_stat": sanitize_rsi_text(r["diff_stat"] or "", max_len=400, single_line=True),
                        "proposal_json": str(r["proposal_json"] or ""),
                    }
                )
        pile: list[dict[str, Any]] = []
        if "rsi_backlog" in tables:
            rows = conn.execute(
                """
                SELECT id, status, priority, title, suggested_files_json, evidence_json
                FROM rsi_backlog
                WHERE status IN ('open', 'in_progress', 'blocked')
                ORDER BY priority DESC, id DESC
                LIMIT 50
                """
            ).fetchall()
            for r in rows:
                try:
                    sug = json.loads(str(r["suggested_files_json"] or "[]"))
                except Exception:
                    sug = []
                try:
                    ev = json.loads(str(r["evidence_json"] or "{}"))
                except Exception:
                    ev = {}
                pile.append(
                    {
                        "id": int(r["id"]),
                        "status": str(r["status"] or ""),
                        "priority": int(r["priority"] or 5),
                        "title": str(r["title"] or ""),
                        "files": list(sug) if isinstance(sug, list) else [],
                        "evidence": ev if isinstance(ev, dict) else {},
                    }
                )
        return merged_runs, pile
    except Exception as exc:
        logger.debug("Read-only memory.db scan skipped: %s", exc)
        return [], []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class HorizonScanner:
    """Zero-polling, deterministic horizon scanner proposing next-stage RSI blueprints."""

    def __init__(
        self,
        *,
        repo_root: Path | str | None = None,
        verify_existing_files: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT
        self.verify_existing_files = bool(verify_existing_files)

    @staticmethod
    def extract_merged_diff_files(recent_merged_runs: Sequence[Mapping[str, Any]]) -> set[str]:
        """Extract all normalized file paths touched by `recent_merged_runs` diffs/proposals."""
        out: set[str] = set()
        for run in recent_merged_runs or ():
            if isinstance(run, Mapping):
                out.update(_extract_paths_from_mapping(run, include_diffs=True))
        return out

    @staticmethod
    def extract_pile_files(existing_pile: Sequence[Mapping[str, Any]]) -> set[str]:
        """Extract all normalized file paths reserved by `existing_pile` entries."""
        out: set[str] = set()
        for item in existing_pile or ():
            if isinstance(item, Mapping):
                out.update(_extract_paths_from_mapping(item, include_diffs=False))
        return out

    def collect_context(
        self,
        *,
        memory: Any = None,
        celestia_autonomy: Any = None,
        blackboard: Any = None,
        simulation_arena: Any = None,
        indexer: Any = None,
        user_twin: Any = None,
        steward_engine: Any = None,
        token_optimizer: Any = None,
        data_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Gather live or read-only on-disk horizon signals without creating any runtime files."""
        d_dir = Path(data_dir) if data_dir is not None else (self.repo_root / "data")

        recent_merged_runs: list[dict[str, Any]] = []
        existing_pile: list[dict[str, Any]] = []
        if memory is not None:
            if hasattr(memory, "list_rsi_runs"):
                try:
                    for r in memory.list_rsi_runs(status="merged", limit=12) or ():
                        if isinstance(r, Mapping):
                            recent_merged_runs.append(dict(r))
                except Exception:
                    pass
            if hasattr(memory, "list_rsi_backlog"):
                try:
                    for st in ("open", "in_progress", "blocked"):
                        for it in memory.list_rsi_backlog(status=st, limit=40) or ():
                            if isinstance(it, Mapping):
                                existing_pile.append(dict(it))
                except Exception:
                    pass
        else:
            db_merged, db_pile = _read_memory_db_readonly(d_dir / "memory.db")
            recent_merged_runs.extend(db_merged)
            existing_pile.extend(db_pile)

        bb_open: list[Any] = []
        bb_obj = blackboard if blackboard is not None else getattr(celestia_autonomy, "blackboard", None)
        if bb_obj is not None and hasattr(bb_obj, "list_items"):
            try:
                bb_open = list(bb_obj.list_items(status="open", limit=20) or [])
            except Exception:
                pass
        else:
            raw_bb = _read_json_safe(d_dir / "celestia_blackboard.json")
            raw_items = raw_bb.get("items") if isinstance(raw_bb, Mapping) else raw_bb
            if isinstance(raw_items, list):
                bb_open = [
                    dict(it)
                    for it in raw_items
                    if isinstance(it, Mapping) and str(it.get("status") or "open").lower() == "open"
                ][-20:]

        arena_findings: list[dict[str, Any]] = []
        if simulation_arena is not None and hasattr(simulation_arena, "list_runs"):
            try:
                for ar in simulation_arena.list_runs(limit=10) or ():
                    if isinstance(ar, Mapping) and (
                        str(ar.get("verdict") or "").upper() == "VULNERABLE"
                        or ar.get("probe_passed") is False
                    ):
                        arena_findings.append(dict(ar))
            except Exception:
                pass
        else:
            raw_arena = _read_json_safe(d_dir / "celestia_arena.json")
            raw_runs = raw_arena.get("runs") if isinstance(raw_arena, Mapping) else raw_arena
            if isinstance(raw_runs, list):
                for ar in raw_runs[-10:]:
                    if isinstance(ar, Mapping) and (
                        str(ar.get("verdict") or "").upper() == "VULNERABLE"
                        or ar.get("probe_passed") is False
                    ):
                        arena_findings.append(dict(ar))

        scorecard: dict[str, Any] = {}
        try:
            scorecard = compute_capability_scorecard(
                memory=memory,
                indexer=indexer,
                user_twin=user_twin,
                steward_engine=steward_engine,
                token_optimizer=token_optimizer,
                data_dir=d_dir,
            )
        except Exception:
            scorecard = {}

        return {
            "recent_merged_runs": recent_merged_runs,
            "existing_pile": existing_pile,
            "blackboard_open_items": bb_open,
            "arena_vulnerable_targets": arena_findings,
            "capability_scorecard": scorecard,
        }

    def _normalize_raw_candidate(
        self,
        raw: Mapping[str, Any],
        *,
        default_signal: str = "external",
        has_telemetry_evidence: bool = False,
    ) -> tuple[BlueprintCandidate | None, str]:
        title = sanitize_rsi_text(raw.get("title") or "", max_len=140, single_line=True)
        slug = _slugify(str(raw.get("slug") or title))
        if not title:
            title = slug.replace("-", " ").title()
        raw_files = raw.get("files_in_scope") or raw.get("files") or ()
        if isinstance(raw_files, str):
            raw_files = [raw_files]
        files = tuple(dict.fromkeys(normalize_repo_path(str(f)) for f in raw_files if normalize_repo_path(str(f))))
        problem = sanitize_rsi_text(raw.get("problem_statement") or title, max_len=1600)
        user_value = sanitize_rsi_text(
            raw.get("user_value") or f"Delivers targeted capability upgrade: {title}",
            max_len=800,
        )
        arch = sanitize_rsi_text(
            raw.get("proposed_architecture")
            or f"Implement '{title}' within {', '.join(files[:4])} with deterministic unit tests.",
            max_len=2400,
        )
        raw_criteria = raw.get("acceptance_criteria") or ()
        if isinstance(raw_criteria, str):
            raw_criteria = [raw_criteria]
        criteria = tuple(
            sanitize_rsi_text(c, max_len=300, single_line=True)
            for c in raw_criteria
            if sanitize_rsi_text(c, max_len=300, single_line=True)
        ) or ("Focused deterministic unit tests pass.",)
        domain = _classify_domain(files, title, str(raw.get("domain") or ""))
        prio = _clamp_priority(raw.get("priority"), default=7)
        raw_sigs = raw.get("source_signals")
        if isinstance(raw_sigs, (list, tuple, set)):
            signals = tuple(dict.fromkeys(str(s) for s in raw_sigs if str(s).strip()))
        else:
            signals = (default_signal,)
        gap_score = float(raw.get("gap_score") or (prio * 10.0))

        # Safety + anti-janitor checks before accepting into pool
        safe_ok, safe_reason = _is_safe_scope(files)
        if not safe_ok:
            return None, f"unsafe_path:{safe_reason}"

        if self.verify_existing_files:
            non_test = [f for f in files if not f.lower().startswith("tests/")]
            if non_test and not any((self.repo_root / f).exists() for f in non_test):
                return None, "missing_target_files"

        impact = evaluate_proposal_impact(
            {
                "title": title,
                "problem_statement": problem,
                "user_value": user_value,
                "proposed_architecture": arch,
            },
            has_telemetry_evidence=has_telemetry_evidence,
        )
        if not impact.get("accepted", False):
            return None, f"janitor_rejected:{impact.get('reason', 'boilerplate')}"

        cand = BlueprintCandidate(
            slug=slug,
            domain=domain,
            priority=prio,
            title=title,
            problem_statement=problem,
            user_value=user_value,
            proposed_architecture=arch,
            files_in_scope=files,
            acceptance_criteria=criteria,
            touches_overlay=bool(raw.get("touches_overlay", False)),
            source_signals=signals,
            gap_score=gap_score,
        )
        return cand, "ok"

    def _synthesize_pool(
        self,
        *,
        recent_merged_runs: Sequence[Mapping[str, Any]],
        blackboard_open_items: Sequence[Any],
        capability_scorecard: Mapping[str, Any],
        arena_vulnerable_targets: Sequence[Mapping[str, Any]],
        extra_candidates: Sequence[Mapping[str, Any]],
        merged_files: set[str],
    ) -> tuple[list[BlueprintCandidate], list[dict[str, Any]]]:
        """Build deduplicated candidate pool across all 5 evidence layers."""
        pool: list[BlueprintCandidate] = []
        by_catalog_key: dict[str, dict[str, Any]] = {}
        rejected: list[dict[str, Any]] = []

        def _touch_catalog(
            entry: dict[str, Any],
            *,
            signal: str,
            priority_boost: int = 0,
            min_priority: int = 0,
            score_delta: float = 0.0,
            problem_note: str = "",
        ) -> None:
            key = str(entry["key"])
            slot = by_catalog_key.get(key)
            if slot is None:
                slot = {
                    "entry": entry,
                    "priority": int(entry["base_priority"]),
                    "score": float(entry["base_priority"]) * 10.0,
                    "signals": [],
                    "notes": [],
                }
                by_catalog_key[key] = slot
            if signal not in slot["signals"]:
                slot["signals"].append(signal)
            slot["priority"] = max(min_priority, min(10, slot["priority"] + priority_boost))
            slot["score"] += score_delta
            if problem_note and problem_note not in slot["notes"]:
                slot["notes"].append(problem_note)

        # Layer 1: Externally supplied candidate blueprints
        for raw in extra_candidates or ():
            if not isinstance(raw, Mapping):
                continue
            cand, reason = self._normalize_raw_candidate(
                raw,
                default_signal="external",
                has_telemetry_evidence=False,
            )
            if cand is None:
                rejected.append(
                    {
                        "slug": _slugify(str(raw.get("slug") or raw.get("title") or "unknown")),
                        "title": str(raw.get("title") or ""),
                        "reason": reason,
                        "files_in_scope": list(raw.get("files_in_scope") or raw.get("files") or ()),
                    }
                )
            else:
                pool.append(cand)

        # Layer 2: Arena vulnerable targets (highest urgency)
        for ar in arena_vulnerable_targets or ():
            if not isinstance(ar, Mapping):
                continue
            target = str(ar.get("target") or "").strip()
            vulns = [sanitize_rsi_text(v, max_len=160, single_line=True) for v in (ar.get("vulnerabilities") or ()) if str(v).strip()]
            blob = f"{target} {' '.join(vulns)}"
            matched = _match_catalog_entry(blob) or _CATALOG_BY_KEY["celestia_arena"]
            note = f"Arena VULNERABLE target '{target or 'probe'}'"
            if vulns:
                note += f": {vulns[0]}"
            _touch_catalog(
                matched,
                signal=f"arena:{_slugify(target or matched['key'], max_len=24)}",
                priority_boost=2,
                min_priority=10,
                score_delta=45.0,
                problem_note=note,
            )

        # Layer 3: Blackboard open items (string or dict)
        for raw_bb in blackboard_open_items or ():
            parsed = _parse_blackboard_entry(raw_bb)
            if parsed is None:
                continue
            bb_text = f"{parsed['title']} {parsed['body']}".strip()
            matched = _match_catalog_entry(bb_text)
            if matched is None:
                # Route unmatched strategic/governance findings by target Shade or autonomy fallback
                shade_map = {
                    "reason": "celestia_reasoner",
                    "space": "celestia_autonomy",
                    "time": "recall",
                    "life": "ouroboros",
                    "death": "immune_system",
                    "economy": "token_optimizer",
                }
                fallback_key = shade_map.get(parsed["target_shade_id"], "celestia_autonomy")
                matched = _CATALOG_BY_KEY[fallback_key]
            prio_val = _BB_PRIO_SCORE.get(parsed["priority"], 7)
            bb_tag = f"blackboard:{parsed['id']}" if parsed["id"] else f"blackboard:{parsed['kind']}"
            _touch_catalog(
                matched,
                signal=bb_tag,
                priority_boost=1 if prio_val >= 8 else 0,
                min_priority=prio_val,
                score_delta=22.0 + prio_val * 2.0,
                problem_note=f"Blackboard [{parsed['id'] or parsed['kind']}] ({parsed['priority']}): {parsed['title']}",
            )

        # Layer 4: Capability Scorecard numeric bottlenecks + bottleneck strings
        sc = capability_scorecard if isinstance(capability_scorecard, Mapping) else {}
        if sc:
            if "user_twin_rules" in sc and int(sc.get("user_twin_rules") or 0) == 0:
                _touch_catalog(
                    _CATALOG_BY_KEY["user_twin"],
                    signal="scorecard:user_twin_rules_zero",
                    min_priority=9,
                    score_delta=32.0,
                    problem_note="Capability Scorecard reports 0 learned User Twin behavioral rules.",
                )
            if "user_twin_survival_rate" in sc:
                try:
                    surv = float(sc.get("user_twin_survival_rate"))
                except (TypeError, ValueError):
                    surv = 1.0
                if surv < 0.85:
                    _touch_catalog(
                        _CATALOG_BY_KEY["user_twin"],
                        signal="scorecard:user_twin_survival_low",
                        min_priority=9,
                        score_delta=28.0 + (0.85 - surv) * 40.0,
                        problem_note=f"Capability Scorecard User Twin first-shot survival rate is {surv:.0%}.",
                    )
            if "rag_chunks" in sc and int(sc.get("rag_chunks") or 0) == 0:
                _touch_catalog(
                    _CATALOG_BY_KEY["indexer"],
                    signal="scorecard:rag_chunks_zero",
                    min_priority=9,
                    score_delta=34.0,
                    problem_note="Capability Scorecard reports 0 indexed Self-RAG chunks.",
                )
            if "steward_handled_count" in sc and int(sc.get("steward_handled_count") or 0) < 2:
                _touch_catalog(
                    _CATALOG_BY_KEY["steward"],
                    signal="scorecard:steward_low_coverage",
                    min_priority=8,
                    score_delta=24.0,
                    problem_note=f"Capability Scorecard reports low Steward coverage ({int(sc.get('steward_handled_count') or 0)} handled action(s)).",
                )
            if int(sc.get("tool_failures_7d") or 0) >= 3:
                cnt = int(sc.get("tool_failures_7d") or 0)
                _touch_catalog(
                    _CATALOG_BY_KEY["immune_system"],
                    signal="scorecard:tool_failures_7d",
                    min_priority=9,
                    score_delta=30.0 + min(20.0, float(cnt) * 1.5),
                    problem_note=f"Capability Scorecard reports {cnt} runtime tool failure(s) in the last 7 days.",
                )
            if int(sc.get("turns_routed") or 0) > 0 and int(sc.get("tokens_saved_total") or 0) == 0:
                _touch_catalog(
                    _CATALOG_BY_KEY["token_optimizer"],
                    signal="scorecard:tokens_saved_zero",
                    min_priority=8,
                    score_delta=24.0,
                    problem_note="Capability Scorecard reports routed turns with 0 total tokens saved.",
                )
            if "capability_score" in sc:
                try:
                    c_score = float(sc.get("capability_score"))
                except (TypeError, ValueError):
                    c_score = 100.0
                if c_score < 70.0:
                    _touch_catalog(
                        _CATALOG_BY_KEY["sentinel"],
                        signal="scorecard:capability_score_low",
                        min_priority=8,
                        score_delta=18.0 + (70.0 - c_score) * 0.5,
                        problem_note=f"Composite capability score is {int(round(c_score))}/100 — establish drift baselines.",
                    )

            for raw_bn in sc.get("bottlenecks") or ():
                bn_txt = sanitize_rsi_text(raw_bn, max_len=240, single_line=True)
                if not bn_txt:
                    continue
                matched = _match_catalog_entry(bn_txt)
                if matched is not None:
                    _touch_catalog(
                        matched,
                        signal="scorecard:bottleneck",
                        min_priority=8,
                        score_delta=20.0,
                        problem_note=f"Scorecard bottleneck: {bn_txt}",
                    )

        # Layer 5a: Next-stage stacking on top of recent_merged_runs
        run_label_by_file: dict[str, str] = {}
        for run in recent_merged_runs or ():
            if not isinstance(run, Mapping):
                continue
            r_label = str(run.get("slug") or run.get("title") or run.get("id") or "recent run").strip()
            for rpath in _extract_paths_from_mapping(run, include_diffs=True):
                run_label_by_file.setdefault(rpath.lower(), sanitize_rsi_text(r_label, max_len=64, single_line=True))

        for mfile in sorted(merged_files):
            mlow = mfile.lower()
            label = run_label_by_file.get(mlow, mfile)
            for downstream_path, stack_reason in NEXT_STAGE_GRAPH.get(mlow, ()):
                entry = _CATALOG_BY_FILE.get(downstream_path.lower())
                if entry is None:
                    continue
                _touch_catalog(
                    entry,
                    signal=f"stack:{label}",
                    priority_boost=1,
                    score_delta=18.0,
                    problem_note=f"Next-stage upgrade stacking on merged '{label}' ({mfile}): {stack_reason}.",
                )

        # Layer 5b: Structural horizon coverage across remaining catalog modules
        for entry in SUBSYSTEM_CATALOG:
            if entry["key"] not in by_catalog_key:
                _touch_catalog(
                    entry,
                    signal="horizon:structural_gap",
                    score_delta=0.0,
                )

        # Materialize catalog entries into BlueprintCandidate instances
        for slot in by_catalog_key.values():
            entry = slot["entry"]
            notes = slot["notes"]
            base_prob = str(entry["problem_statement"])
            prob = f"{base_prob} Evidence: {' | '.join(notes[:3])}" if notes else base_prob
            has_live_ev = any(not s.startswith("horizon:") for s in slot["signals"])
            raw_obj = {
                "slug": entry["slug"],
                "domain": entry["domain"],
                "priority": slot["priority"],
                "title": entry["title"],
                "problem_statement": prob,
                "user_value": entry["user_value"],
                "proposed_architecture": entry["proposed_architecture"],
                "files_in_scope": entry["files_in_scope"],
                "acceptance_criteria": entry["acceptance_criteria"],
                "touches_overlay": False,
                "source_signals": slot["signals"],
                "gap_score": slot["score"],
            }
            cand, reason = self._normalize_raw_candidate(
                raw_obj,
                default_signal="horizon:structural_gap",
                has_telemetry_evidence=has_live_ev,
            )
            if cand is None:
                rejected.append(
                    {
                        "slug": str(entry["slug"]),
                        "title": str(entry["title"]),
                        "reason": reason,
                        "files_in_scope": list(entry["files_in_scope"]),
                    }
                )
            else:
                pool.append(cand)

        return pool, rejected

    def scan_report(
        self,
        context: Mapping[str, Any] | None = None,
        *,
        recent_merged_runs: Sequence[Mapping[str, Any]] | None = None,
        existing_pile: Sequence[Mapping[str, Any]] | None = None,
        blackboard_open_items: Sequence[Any] | None = None,
        capability_scorecard: Mapping[str, Any] | None = None,
        arena_vulnerable_targets: Sequence[Mapping[str, Any]] | None = None,
        extra_candidates: Sequence[Mapping[str, Any]] | None = None,
        scope_mode: str | None = None,
        limit: int = 5,
        domain_quota: Mapping[str, Any] | None = None,
    ) -> ScanReport:
        """Analyze horizon signals and return a full `ScanReport` with disjoint candidates and rejections."""
        ctx = context if isinstance(context, Mapping) else {}

        eff_merged = list(
            recent_merged_runs
            if recent_merged_runs is not None
            else (ctx.get("recent_merged_runs") or ())
        )
        if existing_pile is not None:
            eff_pile = list(existing_pile)
        else:
            eff_pile = list(ctx.get("existing_pile") or ()) + list(
                ctx.get("existing_pile_do_not_duplicate") or ()
            )
        eff_bb = list(
            blackboard_open_items
            if blackboard_open_items is not None
            else (ctx.get("blackboard_open_items") or ())
        )
        eff_sc: Mapping[str, Any] = (
            capability_scorecard
            if capability_scorecard is not None
            else (ctx.get("capability_scorecard") if isinstance(ctx.get("capability_scorecard"), Mapping) else {})
        )
        eff_arena = list(
            arena_vulnerable_targets
            if arena_vulnerable_targets is not None
            else (ctx.get("arena_vulnerable_targets") or ())
        )
        eff_extra = list(extra_candidates or ())
        eff_quota = domain_quota if domain_quota is not None else (
            ctx.get("domain_quota") if isinstance(ctx.get("domain_quota"), Mapping) else None
        )
        raw_mode = scope_mode if scope_mode is not None else str(ctx.get("scope_mode") or "celestia_first")
        eff_mode = str(raw_mode or "celestia_first").strip().lower()
        if eff_mode not in VALID_SCOPE_MODES:
            eff_mode = "celestia_first"
        eff_limit = max(1, min(20, int(limit)))

        pile_files = self.extract_pile_files(eff_pile)
        merged_files = self.extract_merged_diff_files(eff_merged)

        pile_slugs = {
            _slugify(str(it.get("slug") or it.get("title") or ""))
            for it in eff_pile
            if isinstance(it, Mapping) and (it.get("slug") or it.get("title"))
        }
        pile_titles = {
            str(it.get("title") or "").strip().lower()
            for it in eff_pile
            if isinstance(it, Mapping) and str(it.get("title") or "").strip()
        }
        pile_token_sets = [
            _significant_tokens(str(it.get("title") or ""))
            for it in eff_pile
            if isinstance(it, Mapping) and str(it.get("title") or "").strip()
        ]
        for it in eff_pile:
            if isinstance(it, Mapping) and isinstance(it.get("evidence"), Mapping):
                bp = it["evidence"].get("blueprint")
                if isinstance(bp, Mapping):
                    if bp.get("slug"):
                        pile_slugs.add(_slugify(str(bp["slug"])))
                    if bp.get("title"):
                        pile_titles.add(str(bp["title"]).strip().lower())
                        pile_token_sets.append(_significant_tokens(str(bp["title"])))

        merged_slugs = {
            _slugify(str(r.get("slug") or r.get("title") or ""))
            for r in eff_merged
            if isinstance(r, Mapping) and (r.get("slug") or r.get("title"))
        }
        merged_titles = {
            str(r.get("title") or "").strip().lower()
            for r in eff_merged
            if isinstance(r, Mapping) and str(r.get("title") or "").strip()
        }
        merged_token_sets = [
            _significant_tokens(str(r.get("title") or ""))
            for r in eff_merged
            if isinstance(r, Mapping) and str(r.get("title") or "").strip()
        ]

        pool, rejected = self._synthesize_pool(
            recent_merged_runs=eff_merged,
            blackboard_open_items=eff_bb,
            capability_scorecard=eff_sc,
            arena_vulnerable_targets=eff_arena,
            extra_candidates=eff_extra,
            merged_files=merged_files,
        )

        # Filter against domain scope, existing_pile, and recent_merged_runs
        eligible: list[BlueprintCandidate] = []
        for cand in pool:
            if eff_mode == "celestia_only" and cand.domain != "celestia":
                rejected.append(
                    {
                        "slug": cand.slug,
                        "title": cand.title,
                        "reason": "out_of_scope_domain",
                        "files_in_scope": list(cand.files_in_scope),
                    }
                )
                continue
            if scopes_overlap(cand.files_in_scope, pile_files):
                rejected.append(
                    {
                        "slug": cand.slug,
                        "title": cand.title,
                        "reason": "overlaps_existing_pile",
                        "files_in_scope": list(cand.files_in_scope),
                    }
                )
                continue
            c_tokens = _significant_tokens(cand.title)
            if (
                cand.slug in pile_slugs
                or cand.title.strip().lower() in pile_titles
                or any(_jaccard(c_tokens, ts) >= 0.65 for ts in pile_token_sets if ts)
            ):
                rejected.append(
                    {
                        "slug": cand.slug,
                        "title": cand.title,
                        "reason": "duplicates_existing_pile",
                        "files_in_scope": list(cand.files_in_scope),
                    }
                )
                continue
            if scopes_overlap(cand.files_in_scope, merged_files):
                rejected.append(
                    {
                        "slug": cand.slug,
                        "title": cand.title,
                        "reason": "overlaps_recent_merged_run",
                        "files_in_scope": list(cand.files_in_scope),
                    }
                )
                continue
            if (
                cand.slug in merged_slugs
                or cand.title.strip().lower() in merged_titles
                or any(_jaccard(c_tokens, ts) >= 0.65 for ts in merged_token_sets if ts)
            ):
                rejected.append(
                    {
                        "slug": cand.slug,
                        "title": cand.title,
                        "reason": "duplicates_recent_merged_run",
                        "files_in_scope": list(cand.files_in_scope),
                    }
                )
                continue
            eligible.append(cand)

        # Deterministic ranking
        eligible.sort(
            key=lambda c: (
                -c.priority,
                -c.gap_score,
                0 if (eff_mode == "celestia_first" and c.domain == "celestia") else (1 if eff_mode == "celestia_first" else 0),
                c.slug,
            )
        )

        # Greedy selection enforcing strict pairwise disjointness + soft/explicit domain quota
        target_quota: dict[str, int] | None = None
        if eff_quota is not None and ("celestia" in eff_quota or "kiri_core" in eff_quota):
            try:
                q_cel = max(0, int(eff_quota.get("celestia") or 0))
                q_core = max(0, int(eff_quota.get("kiri_core") or 0))
                if q_cel + q_core > 0:
                    target_quota = {"celestia": q_cel, "kiri_core": q_core}
            except (TypeError, ValueError):
                target_quota = None
        elif eff_mode == "celestia_first" and eff_limit >= 2:
            q_cel = max(1, int(round(eff_limit * 0.70)))
            target_quota = {"celestia": q_cel, "kiri_core": max(0, eff_limit - q_cel)}

        selected: list[BlueprintCandidate] = []
        claimed_files: list[str] = []
        claimed_slugs: set[str] = set()
        claimed_titles: set[str] = set()
        domain_counts: dict[str, int] = {"celestia": 0, "kiri_core": 0}

        def _try_select(cand: BlueprintCandidate, *, enforce_quota: bool) -> bool:
            if len(selected) >= eff_limit:
                return False
            if cand.slug in claimed_slugs or cand.title.strip().lower() in claimed_titles:
                return False
            if scopes_overlap(cand.files_in_scope, claimed_files):
                return False
            if enforce_quota and target_quota is not None:
                cap = target_quota.get(cand.domain, 0)
                if domain_counts.get(cand.domain, 0) >= cap:
                    return False
            selected.append(cand)
            claimed_files.extend(cand.files_in_scope)
            claimed_slugs.add(cand.slug)
            claimed_titles.add(cand.title.strip().lower())
            domain_counts[cand.domain] = domain_counts.get(cand.domain, 0) + 1
            return True

        # Pass 1: honor domain quota if configured
        if target_quota is not None:
            for cand in eligible:
                _try_select(cand, enforce_quota=True)
                if len(selected) >= eff_limit:
                    break

        # Pass 2: backfill remaining slots up to eff_limit while preserving disjointness
        if len(selected) < eff_limit:
            for cand in eligible:
                _try_select(cand, enforce_quota=False)
                if len(selected) >= eff_limit:
                    break

        return ScanReport(
            candidates=tuple(selected),
            rejected=tuple(rejected),
            excluded_files_pile=tuple(sorted(pile_files)),
            excluded_files_merged=tuple(sorted(merged_files)),
            signals_analyzed={
                "recent_merged_runs": len(eff_merged),
                "existing_pile": len(eff_pile),
                "blackboard_open_items": len(eff_bb),
                "arena_vulnerable_targets": len(eff_arena),
                "scorecard_bottlenecks": len(eff_sc.get("bottlenecks") or ()) if isinstance(eff_sc, Mapping) else 0,
                "extra_candidates": len(eff_extra),
            },
            generated_at=_utc_now_iso(),
        )

    def scan(
        self,
        context: Mapping[str, Any] | None = None,
        *,
        recent_merged_runs: Sequence[Mapping[str, Any]] | None = None,
        existing_pile: Sequence[Mapping[str, Any]] | None = None,
        blackboard_open_items: Sequence[Any] | None = None,
        capability_scorecard: Mapping[str, Any] | None = None,
        arena_vulnerable_targets: Sequence[Mapping[str, Any]] | None = None,
        extra_candidates: Sequence[Mapping[str, Any]] | None = None,
        scope_mode: str | None = None,
        limit: int = 5,
        domain_quota: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Return a JSON-serializable list of disjoint candidate blueprint dicts."""
        report = self.scan_report(
            context,
            recent_merged_runs=recent_merged_runs,
            existing_pile=existing_pile,
            blackboard_open_items=blackboard_open_items,
            capability_scorecard=capability_scorecard,
            arena_vulnerable_targets=arena_vulnerable_targets,
            extra_candidates=extra_candidates,
            scope_mode=scope_mode,
            limit=limit,
            domain_quota=domain_quota,
        )
        return [c.to_dict() for c in report.candidates]

    def scan_from_sources(
        self,
        *,
        memory: Any = None,
        celestia_autonomy: Any = None,
        blackboard: Any = None,
        simulation_arena: Any = None,
        indexer: Any = None,
        user_twin: Any = None,
        steward_engine: Any = None,
        token_optimizer: Any = None,
        data_dir: Path | str | None = None,
        scope_mode: str = "celestia_first",
        limit: int = 5,
        domain_quota: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Collect live/read-only repository signals and emit disjoint candidate blueprints."""
        ctx = self.collect_context(
            memory=memory,
            celestia_autonomy=celestia_autonomy,
            blackboard=blackboard,
            simulation_arena=simulation_arena,
            indexer=indexer,
            user_twin=user_twin,
            steward_engine=steward_engine,
            token_optimizer=token_optimizer,
            data_dir=data_dir,
        )
        return self.scan(ctx, scope_mode=scope_mode, limit=limit, domain_quota=domain_quota)

    def filter_candidates(
        self,
        raw_candidates: Sequence[Mapping[str, Any]],
        *,
        recent_merged_runs: Sequence[Mapping[str, Any]] = (),
        existing_pile: Sequence[Mapping[str, Any]] = (),
        scope_mode: str = "celestia_first",
        limit: int = 5,
        domain_quota: Mapping[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Filter externally supplied candidate blueprints against overlap, safety, and disjointness rules."""
        eff_mode = str(scope_mode or "celestia_first").strip().lower()
        if eff_mode not in VALID_SCOPE_MODES:
            eff_mode = "celestia_first"
        eff_limit = max(1, min(20, int(limit)))

        pile_files = self.extract_pile_files(existing_pile)
        merged_files = self.extract_merged_diff_files(recent_merged_runs)

        pile_slugs = {
            _slugify(str(it.get("slug") or it.get("title") or ""))
            for it in existing_pile
            if isinstance(it, Mapping) and (it.get("slug") or it.get("title"))
        }
        pile_titles = {
            str(it.get("title") or "").strip().lower()
            for it in existing_pile
            if isinstance(it, Mapping) and str(it.get("title") or "").strip()
        }
        merged_slugs = {
            _slugify(str(r.get("slug") or r.get("title") or ""))
            for r in recent_merged_runs
            if isinstance(r, Mapping) and (r.get("slug") or r.get("title"))
        }
        merged_titles = {
            str(r.get("title") or "").strip().lower()
            for r in recent_merged_runs
            if isinstance(r, Mapping) and str(r.get("title") or "").strip()
        }

        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        claimed_files: list[str] = []
        claimed_slugs: set[str] = set()
        domain_counts: dict[str, int] = {"celestia": 0, "kiri_core": 0}
        target_quota: dict[str, int] | None = None
        if domain_quota is not None and ("celestia" in domain_quota or "kiri_core" in domain_quota):
            try:
                target_quota = {
                    "celestia": max(0, int(domain_quota.get("celestia") or 0)),
                    "kiri_core": max(0, int(domain_quota.get("kiri_core") or 0)),
                }
            except (TypeError, ValueError):
                target_quota = None

        normalized: list[BlueprintCandidate] = []
        for raw in raw_candidates or ():
            if not isinstance(raw, Mapping):
                continue
            cand, reason = self._normalize_raw_candidate(raw, default_signal="external")
            if cand is None:
                rejected.append(
                    {
                        "slug": _slugify(str(raw.get("slug") or raw.get("title") or "unknown")),
                        "title": str(raw.get("title") or ""),
                        "reason": reason,
                        "files_in_scope": list(raw.get("files_in_scope") or raw.get("files") or ()),
                    }
                )
                continue
            if eff_mode == "celestia_only" and cand.domain != "celestia":
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "out_of_scope_domain", "files_in_scope": list(cand.files_in_scope)})
                continue
            if scopes_overlap(cand.files_in_scope, pile_files):
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "overlaps_existing_pile", "files_in_scope": list(cand.files_in_scope)})
                continue
            if cand.slug in pile_slugs or cand.title.strip().lower() in pile_titles:
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "duplicates_existing_pile", "files_in_scope": list(cand.files_in_scope)})
                continue
            if scopes_overlap(cand.files_in_scope, merged_files):
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "overlaps_recent_merged_run", "files_in_scope": list(cand.files_in_scope)})
                continue
            if cand.slug in merged_slugs or cand.title.strip().lower() in merged_titles:
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "duplicates_recent_merged_run", "files_in_scope": list(cand.files_in_scope)})
                continue
            normalized.append(cand)

        normalized.sort(key=lambda c: (-c.priority, -c.gap_score, c.slug))
        for cand in normalized:
            if len(accepted) >= eff_limit:
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "limit_reached", "files_in_scope": list(cand.files_in_scope)})
                continue
            if cand.slug in claimed_slugs:
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "duplicate_in_batch", "files_in_scope": list(cand.files_in_scope)})
                continue
            if scopes_overlap(cand.files_in_scope, claimed_files):
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "overlaps_selected_candidate", "files_in_scope": list(cand.files_in_scope)})
                continue
            if target_quota is not None and domain_counts.get(cand.domain, 0) >= target_quota.get(cand.domain, 0):
                rejected.append({"slug": cand.slug, "title": cand.title, "reason": "domain_quota_reached", "files_in_scope": list(cand.files_in_scope)})
                continue
            accepted.append(cand.to_dict())
            claimed_files.extend(cand.files_in_scope)
            claimed_slugs.add(cand.slug)
            domain_counts[cand.domain] = domain_counts.get(cand.domain, 0) + 1

        return accepted, rejected


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="celestia",
        description="Celestia Foresight Horizon Scanner CLI",
    )
    sub = parser.add_subparsers(dest="command")
    p_fs = sub.add_parser("foresight", help="Run Celestia Foresight commands")
    p_fs.add_argument(
        "--scan",
        action="store_true",
        help="Scan horizon signals and emit a JSON list of candidate blueprints",
    )
    p_fs.add_argument(
        "--context",
        default=None,
        help="Optional path to a JSON context fixture file (or '-' for stdin)",
    )
    p_fs.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root path",
    )
    p_fs.add_argument(
        "--data-dir",
        default=None,
        help="Optional read-only data directory path",
    )
    p_fs.add_argument(
        "--scope-mode",
        choices=VALID_SCOPE_MODES,
        default="celestia_first",
        help="Domain weighting mode (default: celestia_first)",
    )
    p_fs.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Maximum candidate blueprints to emit (1-20, default: 5)",
    )
    p_fs.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def _normalize_cli_argv(argv: Sequence[str] | None) -> list[str]:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0].lower() == "celestia":
        args = args[1:]
    if args and args[0].startswith("-"):
        args = ["foresight", *args]
    return args


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    parser = build_cli_parser()
    norm_argv = _normalize_cli_argv(argv)
    try:
        ns = parser.parse_args(norm_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if ns.command != "foresight" or not bool(getattr(ns, "scan", False)):
        parser.print_usage(err_stream)
        err_stream.write("Specify `celestia foresight --scan` to emit upgrade blueprint candidates.\n")
        return 2

    repo_root = Path(ns.repo_root).resolve() if ns.repo_root else PROJECT_ROOT
    scanner = HorizonScanner(repo_root=repo_root)

    if ns.context:
        try:
            if ns.context == "-":
                raw_text = sys.stdin.read()
            else:
                raw_text = Path(ns.context).read_text(encoding="utf-8")
            ctx_obj = json.loads(raw_text)
            if not isinstance(ctx_obj, Mapping):
                err_stream.write("Error: --context JSON must be an object.\n")
                return 2
        except Exception as exc:
            err_stream.write(f"Error loading --context JSON: {exc}\n")
            return 2
        candidates = scanner.scan(
            ctx_obj,
            scope_mode=ns.scope_mode,
            limit=ns.limit,
        )
    else:
        candidates = scanner.scan_from_sources(
            data_dir=Path(ns.data_dir) if ns.data_dir else None,
            scope_mode=ns.scope_mode,
            limit=ns.limit,
        )

    indent = 2 if bool(ns.pretty) else None
    out_stream.write(json.dumps(candidates, ensure_ascii=False, indent=indent) + "\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
