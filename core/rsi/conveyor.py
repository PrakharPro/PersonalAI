from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from core.bus import Event, EventBus, Priority
from core.rsi.analyzer import RSIProposal, validate_proposal_safety
from core.rsi.capability_scorecard import compute_capability_scorecard, evaluate_proposal_impact
from core.rsi.config import extract_json_dict, run_git_sync, sanitize_rsi_text
from core.rsi.scout import _normalize_scope_set

logger = logging.getLogger("desktop_friend.rsi.conveyor")

VALID_ARCHITECT_SHADES: tuple[str, ...] = ("reason", "space", "time", "life", "death", "economy")
VALID_SCOPE_MODES: tuple[str, ...] = ("celestia_first", "celestia_only", "balanced")

SHADE_DISPLAY_NAMES: dict[str, str] = {
    "reason": "Logos",
    "space": "Asmoday",
    "time": "Istaroth",
    "life": "Naberius",
    "death": "Ronova",
    "economy": "Gremory",
}

CELESTIA_SCOPE_HINTS: tuple[str, ...] = (
    "web/src/components/celestia/modules/ThroneWorkspace.tsx",
    "web/src/components/celestia/modules/ConclavesWorkspace.tsx",
    "web/src/components/celestia/modules/ParliamentWorkspace.tsx",
    "web/src/components/celestia/modules/OuroborosWorkspace.tsx",
    "web/src/components/celestia/modules/ArenaWorkspace.tsx",
    "web/src/components/celestia/modules/ShadeDetailInspector.tsx",
    "web/src/slices/celestiaSlice.ts",
    "core/web_server.py",
    "core/shades.py",
    "core/shade_conclave.py",
    "core/celestia_autonomy.py",
    "core/ouroboros.py",
)

KIRI_CORE_SCOPE_HINTS: tuple[str, ...] = (
    "web/src/views/CommandCenterView.tsx",
    "web/src/views/MemoryJournalView.tsx",
    "web/src/views/RunsView.tsx",
    "core/brain.py",
    "core/steward.py",
    "core/indexer.py",
    "core/user_twin.py",
    "core/vision.py",
    "core/skills.py",
)

_BUREAUCRACY_TITLE_RE = re.compile(
    r"\b(?:"
    r"quorum(?:\s+ledger)?|"
    r"handoff\s+courtesy|"
    r"soft[-\s]?cap\s+guardian|"
    r"token\s+budget\s+guardian|"
    r"predictive\s+throttle|"
    r"horizon\s+scanner|"
    r"veto\s+arbitration|"
    r"conflict\s+resolution|"
    r"ambient\s+reflex\s+layer|"
    r"autonomous\s+proposal\s+engine|"
    r"proactive\s+rsi\s+pipeline|"
    r"survival\s+analytics|"
    r"rule\s+decay\s+detector"
    r")\b",
    re.IGNORECASE,
)

_BUREAUCRACY_NEW_MODULE_RE = re.compile(
    r"^core/[a-z0-9_]+(?:guardian|scanner|ledger|reflexes|throttle|arbitration|analytics|quorum)\.py$",
    re.IGNORECASE,
)

_DEDUPE_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "into", "from", "that", "this", "over", "under",
        "add", "adds", "improve", "improves", "upgrade", "enhance", "build", "create",
        "celestia", "kiri", "shade", "shades", "core", "system", "layer", "engine",
        "module", "support", "feature", "autonomous", "proactive",
    }
)

_INNOVATION_THEMES: tuple[str, ...] = (
    "Celestia Visual & Interactive Cockpit UX (rich interactive widgets, keyboard shortcuts, filters, live visualizers reusing existing /api/* data)",
    "Shade Dialogue Variety, Cross-Conclave Memory & Throne Machiavellian Drama (richer prompts, deeper Shade personality/memory in core/shades.py & core/shade_conclave.py)",
    "Kiri Chat, Voice, Vision & Command Center Polish (faster streaming, cleaner rendering, better Command Center & Memory Journal UX)",
    "Steward Windows OS Superpowers & One-Click Automations (proactive workspace handling, undoable OS helpers, skill workflows)",
    "Speed, Context Caching & Hybrid RAG Recall Precision (faster startup, lower latency, sharper memory & codebase retrieval)",
)

_ARCHITECT_SYSTEM_PROMPT = (
    "You are the **Grand Architect of Celestia** — a full-time, politics-exempt Chief Product & Systems Architect.\n"
    "Your mission is to inspect Kiri & Celestia's real codebase, UI modules, recent merged RSI runs, and telemetry, "
    "and stock a queue of **tangible, lean, high-impact engineering blueprints that the user can immediately SEE or FEEL**.\n\n"
    "STRICT ARCHITECTURAL RULES:\n"
    "1. **BAN INVISIBLE BACKEND BUREAUCRACY:** NEVER propose standalone backend-only governance plumbing "
    "(`quorum ledger`, `courtesy enforcement`, `token budget guardian`, `predictive throttle`, `horizon scanner`, "
    "`veto arbitration`, `conflict resolution`, `ambient reflex layer`, `proposal engine`, `survival analytics`) "
    "unless it directly powers a NEW interactive UI feature in `web/src/*`.\n"
    "2. **USER-VISIBLE IMPACT MANDATE:** Every blueprint MUST deliver either:\n"
    "   (A) A clickable, visual UI/UX upgrade in `web/src/*` (prefer reusing existing `/api/*` endpoints so UI "
    "worktrees stay 100% file-disjoint!); OR\n"
    "   (B) A directly felt intelligence/UX upgrade (smarter Throne & Shade dialogue variety/memory, faster Chat "
    "streaming/context recall, better Windows OS stewardship actions).\n"
    "3. **3-WAY PARALLELISM RULE (NO `core/web_server.py` OR 3-WAY FRONTEND BOTTLENECK):** At most **ONE** blueprint "
    "in your batch may include `core/web_server.py`, and include at least ONE pure backend (`core/*.py` / `plugins/**/*.py`) "
    "blueprint in every 3+ batch so waves run at most 2 frontend `web/src/*` builds + 1 backend build concurrently.\n"
    "4. **LEAN DIFF DISCIPLINE (~150-450 LOC):** Edit existing owner files directly (at most 1-2 existing `.tsx` files per "
    "blueprint; NEVER write 'Create <file>' for files already listed in `fresh_unexplored_files` / `existing_file_line_counts`). "
    "NEVER spawn giant >400-line standalone backend helper modules (`core/*_guardian.py`, `core/*_scanner.py`, `core/*_ledger.py`, `core/*_reflexes.py`).\n"
    "5. **ZERO JANITOR CHURN & ZERO NEAR-DUPLICATES:** Never propose generic `isinstance` checks, `None` guards, "
    "or paraphrased duplicates of `recent_merged_runs`, `already_resolved_titles_do_not_repeat`, or `existing_pile` — use `fresh_unexplored_files` and `innovation_theme`!\n"
    "6. **STRICT FILE-DISJOINTNESS:** Ensure proposed blueprints in this batch touch disjoint `files_in_scope`.\n"
    "7. **ROOT-OF-TRUST IMMUTABILITY:** Never target `launcher.py`, `core/tools/catastrophic_fuse.py`, `.env*`, "
    "or `data/*`. Preserve `ui/overlay.py` <60MB policy and byte-identical `STATIC_SYSTEM_PROMPT`.\n"
    "8. **READY-TO-BUILD SPECS & PYTHON TESTS ONLY:** Every blueprint MUST reference exact existing repository paths in `files_in_scope` "
    "plus a unique Python test file `tests/test_*.py` (NEVER `.ts`, `.tsx`, `.js`, or `.jsx` under `tests/` — frontend builds are verified via `npm run build`), "
    "a concrete lean `proposed_architecture`, and verifiable `acceptance_criteria`.\n\n"
    "Respond with ONLY a single raw JSON object (no markdown fences, no commentary):\n"
    "{\n"
    '  "blueprints": [\n'
    "    {\n"
    '      "slug": "short-kebab-slug",\n'
    '      "domain": "celestia",\n'
    '      "priority": 9,\n'
    '      "title": "Concise user-visible upgrade title",\n'
    '      "problem_statement": "Concrete user-visible UX or intelligence gap in actual Celestia/Kiri files",\n'
    '      "user_value": "Exactly what the user will see, click, or feel once merged",\n'
    '      "proposed_architecture": "Lean (~150-450 LOC) concrete edits to existing owner files + unit tests",\n'
    '      "files_in_scope": ["web/src/components/celestia/modules/ThroneWorkspace.tsx", "tests/test_example.py"],\n'
    '      "acceptance_criteria": ["User-visible UI/behavior verified", "Deterministic pytest/tsc passes"],\n'
    '      "touches_overlay": false\n'
    "    }\n"
    "  ]\n"
    "}"
)


def _significant_title_tokens(text: str) -> set[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return {t for t in raw_tokens if len(t) >= 3 and t not in _DEDUPE_STOPWORDS}


def title_similarity_jaccard(a: str, b: str) -> float:
    """Return Jaccard overlap of significant title/slug tokens for near-duplicate blocking."""
    ta = _significant_title_tokens(a)
    tb = _significant_title_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


_INVALID_TEST_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_NEAR_DUP_JACCARD_THRESHOLD: float = 0.38
_SAME_UI_RESOLVED_JACCARD_THRESHOLD: float = 0.25


def find_invalid_test_paths(files_in_scope: Sequence[str]) -> list[str]:
    """Return any non-Python JS/TS test paths under `tests/` (pytest only executes `tests/test_*.py`)."""
    bad: list[str] = []
    for raw in files_in_scope or ():
        norm = str(raw or "").replace("\\", "/").strip()
        low = norm.lower()
        if low.startswith("tests/") and low.endswith(_INVALID_TEST_EXTS):
            bad.append(norm)
    return bad


def _primary_ui_tsx_files(files_in_scope: Sequence[str]) -> set[str]:
    out: set[str] = set()
    for raw in files_in_scope or ():
        norm = str(raw or "").replace("\\", "/").strip().lower()
        if norm.startswith("web/src/") and norm.endswith(".tsx"):
            out.add(norm)
    return out


def _count_file_lines(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def detect_hallucinated_or_oversized_ui_spec(prop: RSIProposal, repo_root: Path) -> str | None:
    """Reject specs that tell the builder to 'Create <already_existing_file>' or rewrite 3+ large `.tsx` files at once."""
    norm_files = [str(f).replace("\\", "/").strip() for f in (prop.files_in_scope or ()) if str(f).strip()]
    arch_blob = f"{prop.proposed_architecture or ''}\n{prop.problem_statement or ''}"
    existing_large_tsx: list[tuple[str, int]] = []

    for rel in norm_files:
        if rel.lower().startswith("tests/"):
            continue
        p = repo_root / rel
        if not p.is_file():
            continue
        lines = _count_file_lines(p)
        if rel.lower().startswith("web/src/") and rel.lower().endswith(".tsx") and lines >= 250:
            existing_large_tsx.append((rel, lines))
        if lines >= 80:
            base = Path(rel).name
            # Match explicit "Create <path/filename>" or "Create new file <path/filename>" or "Create three new files ... <filename>"
            direct_pat = re.compile(
                rf"\bcreate\s+(?:a\s+|the\s+)?(?:new\s+)?(?:(?:file|module|component)\s+)?[`'\"]?(?:{re.escape(rel)}|{re.escape(base)})[`'\"]?(?![\w/.-])",
                re.IGNORECASE,
            )
            multi_pat = re.compile(
                rf"\bcreate\s+(?:two|three|four|\d+)\s+(?:new\s+)?(?:files?|modules?|components?)\b([^.\n;]{{0,140}})\b{re.escape(base)}\b",
                re.IGNORECASE,
            )
            multi_m = multi_pat.search(arch_blob)
            is_extraction_ref = bool(
                multi_m
                and re.search(
                    r"\b(?:from|out\s+of|extracted\s+from|split\s+from|wired\s+into|hooked\s+into|called\s+(?:from|by)|inside|for)\b",
                    multi_m.group(1),
                    re.IGNORECASE,
                )
            )
            if direct_pat.search(arch_blob) or (multi_m and not is_extraction_ref):
                return f"hallucinated_create_existing:{rel} ({lines} LOC already exists on disk)"

    if len(existing_large_tsx) >= 3:
        names = ", ".join(f"{r}({n}L)" for r, n in existing_large_tsx[:4])
        return f"oversized_ui_blast_radius:targets {len(existing_large_tsx)} large existing TSX files ({names})"
    return None


def is_invisible_bureaucracy_blueprint(prop: RSIProposal, repo_root: Path | None = None) -> tuple[bool, str]:
    """Reject backend-only governance-plumbing blueprints that add no visible UI or tangible user capability."""
    norm_files = [str(f).replace("\\", "/").strip() for f in (prop.files_in_scope or ()) if str(f).strip()]
    touches_ui = any(f.lower().startswith("web/src/") for f in norm_files)
    if touches_ui:
        return False, ""
    blob = f"{prop.title} {prop.slug}"
    m = _BUREAUCRACY_TITLE_RE.search(blob)
    if m:
        return True, f"backend-only governance bureaucracy ('{m.group(0)}') with no UI surface"
    for f in norm_files:
        if _BUREAUCRACY_NEW_MODULE_RE.match(f):
            if repo_root is None or not (repo_root / f).exists():
                return True, f"spawns standalone backend bureaucracy module '{f}' with no UI surface"
    return False, ""


def _now_iso(now_utc: datetime | None = None) -> str:
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _classify_blueprint_domain(
    files_in_scope: Sequence[str],
    title: str = "",
    explicit_domain: str = "",
) -> str:
    dom = str(explicit_domain or "").strip().lower()
    if dom in ("celestia", "kiri_core"):
        return dom
    norm_files = [str(f).replace("\\", "/").strip().lower() for f in files_in_scope if str(f).strip()]
    celestia_markers = (
        "celestia",
        "shade",
        "ouroboros",
        "simulation_arena",
        "foresight",
        "prompt_evolver",
        "tree_of_thought",
    )
    for f in norm_files:
        if any(m in f for m in celestia_markers):
            return "celestia"
    t_low = str(title or "").lower()
    if any(m in t_low for m in ("celestia", "shade", "conclave", "throne", "parliament", "ouroboros", "arena", "logos", "ronova", "gremory", "naberius", "istaroth", "asmoday")):
        return "celestia"
    return "kiri_core"


def _slugify(raw: str, max_len: int = 44) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(raw or "").strip().lower()).strip("-")
    if not s:
        s = f"upgrade-{uuid.uuid4().hex[:6]}"
    return s[:max_len].strip("-") or "upgrade"


def _blueprint_fingerprint(slug: str, files_in_scope: Sequence[str], title: str) -> str:
    norm_files = sorted(_normalize_scope_set(files_in_scope))
    basis = f"arch:{_slugify(slug)}:{'|'.join(norm_files[:4]) or _slugify(title)}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]


def _proposal_from_backlog_item(item: Mapping[str, Any]) -> RSIProposal | None:
    """Build a ready-to-run `RSIProposal` from a backlog item's embedded blueprint or suggested_files."""
    ev = item.get("evidence") if isinstance(item.get("evidence"), Mapping) else {}
    raw_bp = ev.get("blueprint") if isinstance(ev, Mapping) else None
    raw_id = item.get("id")
    bid: int | None = None
    if raw_id is not None and not isinstance(raw_id, bool):
        try:
            bid = int(raw_id)
        except (TypeError, ValueError):
            bid = None

    last_err = str(ev.get("last_error") or "").strip() if isinstance(ev, Mapping) else ""
    retry_note = f"\n\n[PRIOR ATTEMPT FAILURE CONTEXT — FIX THIS ROOT CAUSE]: {last_err[:400]}" if last_err else ""

    if isinstance(raw_bp, Mapping) and raw_bp.get("title") and raw_bp.get("proposed_architecture"):
        bp_copy = dict(raw_bp)
        bp_copy["backlog_id"] = bid
        if retry_note:
            bp_copy["problem_statement"] = str(bp_copy.get("problem_statement") or item.get("problem_statement") or "") + retry_note
        try:
            prop = RSIProposal.from_mapping(bp_copy, fallback_problem=str(item.get("problem_statement") or ""))
            safe_ok, _ = validate_proposal_safety(prop)
            if safe_ok and prop.files_in_scope:
                return prop
        except Exception:
            pass

    # Fallback synthesis for legacy backlog items that already declare concrete `suggested_files`
    files = [str(f).strip() for f in (item.get("suggested_files") or ()) if str(f).strip()]
    if not files:
        return None
    title = sanitize_rsi_text(item.get("title") or "RSI Upgrade", max_len=160, single_line=True)
    prob = sanitize_rsi_text(str(item.get("problem_statement") or title) + retry_note, max_len=2400)
    try:
        prop = RSIProposal.from_mapping(
            {
                "backlog_id": bid,
                "slug": _slugify(title),
                "title": title,
                "problem_statement": prob,
                "user_value": f"Resolves prioritized RSI backlog item #{bid or '?'}: {title}",
                "proposed_architecture": (
                    f"Implement targeted capability/hardening fix for '{title}' within {', '.join(files[:5])} "
                    "with focused deterministic unit tests covering the exact behavior."
                ),
                "files_in_scope": files,
                "acceptance_criteria": [
                    f"All requirements of '{title}' are implemented cleanly inside scoped files.",
                    "Deterministic unit tests pass with zero regressions.",
                ],
                "touches_overlay": any("overlay.py" in f.replace("\\", "/").lower() for f in files),
            },
            fallback_problem=prob,
        )
        safe_ok, _ = validate_proposal_safety(prop)
        return prop if safe_ok else None
    except Exception:
        return None


@dataclass(slots=True)
class ConveyorConfig:
    enabled: bool = True
    auto_refill: bool = True
    auto_drain: bool = True
    architect_shade_id: str = "reason"
    scope_mode: str = "celestia_first"
    low_watermark: int = 3
    high_watermark: int = 8
    max_parallel_per_wave: int = 3
    max_item_strikes: int = 2
    max_consecutive_failed_waves: int = 3
    refill_check_interval_s: float = 60.0
    post_wave_settle_s: float = 6.0
    boot_resume_delay_s: float = 8.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "auto_refill": bool(self.auto_refill),
            "auto_drain": bool(self.auto_drain),
            "architect_shade_id": self.architect_shade_id,
            "scope_mode": self.scope_mode,
            "low_watermark": int(self.low_watermark),
            "high_watermark": int(self.high_watermark),
            "max_parallel_per_wave": int(self.max_parallel_per_wave),
            "max_item_strikes": int(self.max_item_strikes),
            "max_consecutive_failed_waves": int(self.max_consecutive_failed_waves),
            "refill_check_interval_s": float(self.refill_check_interval_s),
            "post_wave_settle_s": float(self.post_wave_settle_s),
            "boot_resume_delay_s": float(self.boot_resume_delay_s),
        }


class GrandArchitectProducer:
    """Dedicated politics-exempt Architect Shade blueprint generator with 70/30 Celestia-First weighting."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        brain: Any = None,
        heavenly_principles: Any = None,
        tool_registry: Any = None,
        state: Any = None,
        simulation_arena: Any = None,
        user_twin: Any = None,
        indexer: Any = None,
        celestia_autonomy: Any = None,
        scout: Any = None,
        architect_runner: Callable[..., Any] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.brain = brain
        self.hp = heavenly_principles
        self.tool_registry = tool_registry
        self.state = state
        self.simulation_arena = simulation_arena
        self.user_twin = user_twin
        self.indexer = indexer
        self.celestia_autonomy = celestia_autonomy
        self.scout = scout
        self._architect_runner = architect_runner
        self._theme_cursor: int = 0

    def _discover_fresh_repo_targets(self, recent_merged_diff_blob: str = "") -> dict[str, list[str]]:
        """Scan real repo UI and core modules, prioritizing files NOT recently modified so Logos never runs dry."""
        recent_low = str(recent_merged_diff_blob or "").lower()
        cel_ui: list[str] = []
        app_ui: list[str] = []
        core_mods: list[str] = []

        def _collect(rel_dir: str, glob_pat: str, out: list[str]) -> None:
            base = self.repo_root / rel_dir
            if not base.is_dir():
                return
            for p in sorted(base.rglob(glob_pat)):
                if not p.is_file():
                    continue
                rel = p.relative_to(self.repo_root).as_posix()
                if rel.endswith((".d.ts", "__init__.py")) or "/test" in rel.lower():
                    continue
                if rel in ("launcher.py", "core/tools/catastrophic_fuse.py", "core/web_server.py"):
                    continue
                out.append(rel)

        _collect("web/src/components/celestia", "*.tsx", cel_ui)
        _collect("web/src/views", "*.tsx", app_ui)
        _collect("web/src/components", "*.tsx", app_ui)
        _collect("core", "*.py", core_mods)
        _collect("plugins/rules", "*.py", core_mods)

        def _prefer_fresh(paths: list[str], limit: int) -> list[str]:
            seen: set[str] = set()
            fresh: list[str] = []
            stale: list[str] = []
            for p in paths:
                if p in seen:
                    continue
                seen.add(p)
                if p.lower() in recent_low:
                    stale.append(p)
                else:
                    fresh.append(p)
            return (fresh + stale)[:limit]

        return {
            "celestia_ui_fresh": _prefer_fresh(cel_ui, 12),
            "app_ui_fresh": _prefer_fresh(app_ui, 10),
            "core_and_plugins_fresh": _prefer_fresh(core_mods, 14),
        }

    def _current_head_sha(self) -> str:
        try:
            proc = run_git_sync(self.repo_root, ["rev-parse", "HEAD"], timeout_s=8.0)
            if proc.returncode == 0:
                return (proc.stdout or "").strip()
        except Exception:
            pass
        return ""

    def _recent_git_commits(self, limit: int = 8) -> list[str]:
        try:
            proc = run_git_sync(self.repo_root, ["log", f"-n{max(1, int(limit))}", "--oneline"], timeout_s=8.0)
            if proc.returncode == 0 and proc.stdout:
                return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()][:limit]
        except Exception:
            pass
        return []

    def _compute_domain_targets(
        self,
        *,
        open_items: Sequence[Mapping[str, Any]],
        slots_to_fill: int,
        scope_mode: str,
    ) -> tuple[int, int]:
        """Compute (target_celestia_count, target_kiri_core_count) for the next stocking wave."""
        if slots_to_fill <= 0:
            return (0, 0)
        mode = str(scope_mode or "celestia_first").strip().lower()
        if mode == "celestia_only":
            return (slots_to_fill, 0)
        target_ratio = 0.70 if mode == "celestia_first" else 0.50
        cur_cel = 0
        for it in open_items:
            ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
            dom = _classify_blueprint_domain(
                it.get("suggested_files") or (),
                str(it.get("title") or ""),
                str(ev.get("domain") or ""),
            )
            if dom == "celestia":
                cur_cel += 1
        final_total = len(open_items) + slots_to_fill
        desired_cel_total = max(1, int(round(final_total * target_ratio)))
        need_cel = max(0, min(slots_to_fill, desired_cel_total - cur_cel))
        need_core = max(0, slots_to_fill - need_cel)
        return (need_cel, need_core)

    def _build_architect_context(
        self,
        *,
        architect_shade_id: str,
        scope_mode: str,
        slots_to_fill: int,
        open_items: Sequence[Mapping[str, Any]],
        blocked_items: Sequence[Mapping[str, Any]],
        in_progress_items: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        need_cel, need_core = self._compute_domain_targets(
            open_items=open_items,
            slots_to_fill=slots_to_fill,
            scope_mode=scope_mode,
        )
        recent_merged: list[dict[str, Any]] = []
        if self.memory is not None and hasattr(self.memory, "list_rsi_runs"):
            try:
                for r in (self.memory.list_rsi_runs(status="merged", limit=6) or []):
                    recent_merged.append(
                        {
                            "id": r.get("id"),
                            "slug": r.get("slug"),
                            "title": sanitize_rsi_text(r.get("title") or "", max_len=140, single_line=True),
                            "diff_stat": sanitize_rsi_text(r.get("diff_stat") or "", max_len=240, single_line=True),
                        }
                    )
            except Exception:
                pass

        arena_findings: list[dict[str, Any]] = []
        if self.simulation_arena is not None and hasattr(self.simulation_arena, "list_runs"):
            try:
                for ar in (self.simulation_arena.list_runs(limit=5) or []):
                    if str(ar.get("verdict") or "").upper() == "VULNERABLE" or ar.get("probe_passed") is False:
                        arena_findings.append(
                            {
                                "target": ar.get("target"),
                                "verdict": ar.get("verdict"),
                                "vulnerabilities": list(ar.get("vulnerabilities") or [])[:2],
                            }
                        )
            except Exception:
                pass

        blackboard_open: list[str] = []
        bb = getattr(self.celestia_autonomy, "blackboard", None)
        if bb is not None and hasattr(bb, "list_items"):
            try:
                for it in (bb.list_items(status="open", limit=8) or []):
                    blackboard_open.append(f"[{it.get('id')}] ({it.get('kind')}/{it.get('priority')}) {str(it.get('title') or '')[:120]}")
            except Exception:
                pass

        scorecard: dict[str, Any] = {}
        try:
            scorecard = compute_capability_scorecard(
                memory=self.memory,
                indexer=self.indexer,
                user_twin=self.user_twin,
                steward_engine=getattr(self.state, "steward_engine", None) if self.state is not None else None,
                token_optimizer=getattr(self.state, "token_optimizer", None) if self.state is not None else None,
                data_dir=self.repo_root / "data",
            )
        except Exception:
            pass

        existing_pile = [
            {
                "id": it.get("id"),
                "status": it.get("status"),
                "priority": it.get("priority"),
                "title": it.get("title"),
                "files": list(it.get("suggested_files") or [])[:5],
            }
            for it in (*open_items, *in_progress_items, *blocked_items)
        ]

        merged_diff_blob = " ".join(str(r.get("diff_stat") or "") for r in recent_merged)
        fresh_targets = self._discover_fresh_repo_targets(merged_diff_blob)
        existing_line_counts: dict[str, int] = {}
        for bucket in fresh_targets.values():
            for rel in bucket:
                if rel not in existing_line_counts:
                    p = self.repo_root / rel
                    if p.is_file():
                        existing_line_counts[rel] = _count_file_lines(p)
        theme = _INNOVATION_THEMES[self._theme_cursor % len(_INNOVATION_THEMES)]
        self._theme_cursor += 1

        resolved_titles = []
        if self.memory is not None and hasattr(self.memory, "list_rsi_backlog"):
            try:
                resolved_titles = [
                    str(it.get("title") or "")
                    for it in (self.memory.list_rsi_backlog(status="resolved", limit=20) or [])
                    if str(it.get("title") or "").strip()
                ]
            except Exception:
                pass

        return {
            "architect_shade": f"{SHADE_DISPLAY_NAMES.get(architect_shade_id, architect_shade_id)} ({architect_shade_id})",
            "scope_mode": scope_mode,
            "requested_blueprints": slots_to_fill,
            "innovation_theme": theme,
            "domain_quota": {
                "celestia": need_cel,
                "kiri_core": need_core,
                "celestia_focus_files": list(CELESTIA_SCOPE_HINTS),
                "kiri_core_focus_files": list(KIRI_CORE_SCOPE_HINTS),
            },
            "fresh_unexplored_files": fresh_targets,
            "existing_file_line_counts": existing_line_counts,
            "recent_merged_runs": recent_merged,
            "already_resolved_titles_do_not_repeat": resolved_titles[:20],
            "recent_git_commits": self._recent_git_commits(limit=6),
            "existing_pile_do_not_duplicate": existing_pile[:20],
            "arena_vulnerable_targets": arena_findings,
            "blackboard_open_items": blackboard_open[:6],
            "capability_scorecard": scorecard,
        }

    def revalidate_pile_against_head(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Auto-clean open duplicates, stale deleted-file specs, and excess blocked items so the pile never clogs."""
        if self.memory is None or not hasattr(self.memory, "list_rsi_backlog"):
            return {"pruned": 0, "checked": 0}
        open_items = list(self.memory.list_rsi_backlog(status="open", limit=40) or [])
        resolved_items = list(self.memory.list_rsi_backlog(status="resolved", limit=40) or [])
        blocked_items = list(self.memory.list_rsi_backlog(status="blocked", limit=20) or [])
        merged_runs = list(self.memory.list_rsi_runs(status="merged", limit=25) or []) if hasattr(self.memory, "list_rsi_runs") else []

        merged_slugs = {str(r.get("slug") or "").strip().lower() for r in merged_runs if str(r.get("slug") or "").strip()}
        resolved_titles = [
            *(str(r.get("title") or "").strip() for r in merged_runs if str(r.get("title") or "").strip()),
            *(str(it.get("title") or "").strip() for it in resolved_items if str(it.get("title") or "").strip()),
        ]
        resolved_titles_low = {t.lower() for t in resolved_titles}
        resolved_test_files = {
            str(f).replace("\\", "/").strip().lower()
            for it in resolved_items
            for f in (it.get("suggested_files") or ())
            if str(f).replace("\\", "/").strip().lower().startswith("tests/test_")
        }
        resolved_ui_entries: list[tuple[str, set[str]]] = [
            (str(it.get("title") or "").strip(), _primary_ui_tsx_files(it.get("suggested_files") or ()))
            for it in resolved_items
            if _primary_ui_tsx_files(it.get("suggested_files") or ())
        ]

        pruned = 0
        for it in open_items:
            bid = int(it["id"])
            ev = dict(it.get("evidence") or {}) if isinstance(it.get("evidence"), Mapping) else {}
            bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
            bp_slug = str(bp.get("slug") or _slugify(str(it.get("title") or ""))).strip().lower()
            it_title = str(it.get("title") or "").strip()
            it_title_low = it_title.lower()
            files = [str(f).replace("\\", "/").strip() for f in (it.get("suggested_files") or ()) if str(f).strip()]
            item_test_files = {f.lower() for f in files if f.lower().startswith("tests/test_")}
            item_ui_tsx = _primary_ui_tsx_files(files)
            has_invalid_tests = bool(find_invalid_test_paths(files))
            is_near_merged = any(title_similarity_jaccard(it_title, mt) >= _NEAR_DUP_JACCARD_THRESHOLD for mt in resolved_titles)
            is_same_ui_dup = bool(
                item_ui_tsx
                and any(
                    (item_ui_tsx & r_tsx) and title_similarity_jaccard(it_title, r_title) >= _SAME_UI_RESOLVED_JACCARD_THRESHOLD
                    for r_title, r_tsx in resolved_ui_entries
                )
            )
            shares_resolved_test = bool(item_test_files & resolved_test_files)
            if (
                has_invalid_tests
                or (bp_slug and bp_slug in merged_slugs)
                or (it_title_low and it_title_low in resolved_titles_low)
                or is_near_merged
                or is_same_ui_dup
                or shares_resolved_test
            ):
                self.memory.update_rsi_backlog_item(bid, status="dismissed", now=now_utc)
                pruned += 1
                continue
            prop_chk = _proposal_from_backlog_item(it)
            if prop_chk is not None and detect_hallucinated_or_oversized_ui_spec(prop_chk, self.repo_root):
                self.memory.update_rsi_backlog_item(bid, status="dismissed", now=now_utc)
                pruned += 1
                continue
            if str(it.get("source") or "") == "grand_architect" and files:
                src_files = [f for f in files if not f.lower().startswith("tests/")]
                if src_files and all(not (self.repo_root / f).exists() for f in src_files):
                    self.memory.update_rsi_backlog_item(bid, status="dismissed", now=now_utc)
                    pruned += 1
                    continue

        # Auto-sweep oldest quarantined `blocked` items beyond 3 so failed specs never clog the UI bin
        if len(blocked_items) > 3:
            ordered_blocked = sorted(blocked_items, key=lambda x: str(x.get("updated_at") or ""))
            for old_b in ordered_blocked[: len(blocked_items) - 3]:
                self.memory.update_rsi_backlog_item(int(old_b["id"]), status="dismissed", now=now_utc)
                pruned += 1

        return {"pruned": pruned, "checked": len(open_items)}

    async def stock_blueprints(
        self,
        *,
        architect_shade_id: str = "reason",
        scope_mode: str = "celestia_first",
        high_watermark: int = 8,
        max_new_per_sweep: int = 4,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Run one politics-exempt Grand Architect sweep and insert validated blueprints up to `high_watermark`."""
        if self.memory is None or not hasattr(self.memory, "list_rsi_backlog"):
            return {"ok": False, "stocked": 0, "error": "MemoryStore unavailable"}

        reval = await asyncio.to_thread(self.revalidate_pile_against_head, now_utc=now_utc)
        open_items = await asyncio.to_thread(self.memory.list_rsi_backlog, status="open", limit=50)
        in_prog_items = await asyncio.to_thread(self.memory.list_rsi_backlog, status="in_progress", limit=20)
        blocked_items = await asyncio.to_thread(self.memory.list_rsi_backlog, status="blocked", limit=20)

        eff_high = max(1, min(20, int(high_watermark)))
        # Count both open + in_progress against high_watermark so in-flight items returning to open never overflow the pile
        active_pile_count = len(open_items) + len(in_prog_items)
        slots_needed = max(0, eff_high - active_pile_count)
        if slots_needed <= 0:
            return {
                "ok": True,
                "skipped": True,
                "reason": "pile_at_watermark",
                "stocked": 0,
                "open_count": len(open_items),
                "in_progress_count": len(in_prog_items),
                "revalidated": reval,
            }

        batch_target = min(slots_needed, max(1, int(max_new_per_sweep)))
        context_payload = await asyncio.to_thread(
            self._build_architect_context,
            architect_shade_id=architect_shade_id,
            scope_mode=scope_mode,
            slots_to_fill=batch_target,
            open_items=open_items,
            blocked_items=blocked_items,
            in_progress_items=in_prog_items,
        )

        prompt = (
            f"{_ARCHITECT_SYSTEM_PROMPT}\n\n"
            f"Design {batch_target} concrete, file-disjoint upgrade blueprint(s) matching the `domain_quota` below.\n"
            f"Context JSON:\n{json.dumps(context_payload, ensure_ascii=True)}"
        )

        raw_data: dict[str, Any] | None = None
        runner_used = "none"
        last_err = ""

        # 1. Custom injected runner (for tests or custom providers)
        if callable(self._architect_runner):
            try:
                res = self._architect_runner(
                    shade_id=architect_shade_id,
                    prompt=prompt,
                    context=context_payload,
                )
                if asyncio.iscoroutine(res):
                    res = await res
                if isinstance(res, Mapping):
                    raw_data = dict(res)
                elif isinstance(res, str):
                    raw_data = extract_json_dict(res)
                runner_used = "custom_runner"
            except Exception as exc:
                last_err = str(exc)

        # 2. Fast single-shot HybridBrain structured JSON sweep (~20s on Key-2, zero 150s tool-loop timeout)
        if raw_data is None and self.brain is not None:
            json_caller = getattr(self.brain, "call_structured_json", None) or getattr(self.brain, "call_deepseek_json", None)
            if callable(json_caller):
                try:
                    resp_obj = await json_caller(
                        [
                            {"role": "system", "content": _ARCHITECT_SYSTEM_PROMPT},
                            {"role": "user", "content": json.dumps(context_payload, ensure_ascii=True)},
                        ],
                        timeout_s=90.0,
                    )
                    if isinstance(resp_obj, Mapping) and isinstance(resp_obj.get("data"), Mapping):
                        raw_data = dict(resp_obj["data"])
                        runner_used = f"architect_fast_json:{architect_shade_id}"
                except Exception as exc:
                    last_err = f"Fast JSON architect sweep failed ({type(exc).__name__}: {exc})"
                    logger.warning("GrandArchitect fast JSON sweep failed (%s): %s: %s", architect_shade_id, type(exc).__name__, exc)

        # 3. Fallback: lean 2-step Shade invocation (politics-exempt, Key-2 subconscious lane)
        if raw_data is None and self.hp is not None and self.brain is not None and hasattr(self.hp, "invoke_shade"):
            try:
                from core.tools.registry import ToolContext
                from core.tools.workspace import WorkspaceManager

                ws_mgr = WorkspaceManager(
                    {"desktop_friend": self.repo_root},
                    default_workspace="desktop_friend",
                    project_root=self.repo_root,
                )
                tctx = ToolContext(
                    memory=self.memory,
                    brain=self.brain,
                    state=self.state,
                    workspace_manager=ws_mgr,
                    registry=self.tool_registry,
                    trigger_source="grand_architect",
                    trust_mode="plan",
                    active_workspace_path=str(self.repo_root),
                    thread_id=f"grand_architect_{architect_shade_id}",
                )
                from core.brain import BrainContext

                bctx = BrainContext(
                    surface="chat_window",
                    workspace_path=str(self.repo_root),
                    trust_mode="plan",
                    actions_allowed=False,
                    lookup_allowed=False,
                    screen_peek_allowed=False,
                    thread_id=f"grand_architect_{architect_shade_id}",
                    key_lane="steward",
                )
                res = await asyncio.wait_for(
                    self.hp.invoke_shade(
                        architect_shade_id,
                        prompt,
                        brain=self.brain,
                        registry=self.tool_registry,
                        tool_ctx=tctx,
                        context=bctx,
                        max_steps=2,
                        max_calls=2,
                        mode="autonomous",
                        requester="grand_architect",
                        execution_source="grand_architect",
                    ),
                    timeout=75.0,
                )
                raw_reply = str(res.get("reply") or "") if isinstance(res, Mapping) else str(res or "")
                raw_data = extract_json_dict(raw_reply)
                runner_used = f"shade:{architect_shade_id}"
            except Exception as exc:
                last_err = f"Shade architect sweep failed ({type(exc).__name__}: {exc})"
                logger.warning("GrandArchitect Shade invocation failed (%s): %s: %s", architect_shade_id, type(exc).__name__, exc)

        if not isinstance(raw_data, Mapping):
            return {
                "ok": False,
                "stocked": 0,
                "runner": runner_used,
                "error": last_err or "Architect sweep returned no valid JSON blueprints.",
                "revalidated": reval,
            }

        raw_list = raw_data.get("blueprints")
        if not isinstance(raw_list, list):
            raw_list = raw_data.get("proposals")
        if not isinstance(raw_list, list):
            return {
                "ok": True,
                "stocked": 0,
                "runner": runner_used,
                "reason": "empty_blueprints_list",
                "revalidated": reval,
            }

        existing_fps = {str(it.get("fingerprint") or "") for it in (*open_items, *in_prog_items, *blocked_items)}
        existing_titles = {str(it.get("title") or "").strip().lower() for it in (*open_items, *in_prog_items, *blocked_items)}
        resolved_backlog_rows = await asyncio.to_thread(self.memory.list_rsi_backlog, status="resolved", limit=40)
        recent_merged_rows = (
            await asyncio.to_thread(self.memory.list_rsi_runs, status="merged", limit=25)
            if hasattr(self.memory, "list_rsi_runs")
            else []
        )
        known_titles_for_jaccard: list[str] = [
            *(str(it.get("title") or "") for it in (*open_items, *in_prog_items, *blocked_items, *resolved_backlog_rows)),
            *(str(r.get("title") or "") for r in (recent_merged_rows or [])),
        ]
        known_test_files: set[str] = {
            str(f).replace("\\", "/").strip().lower()
            for it in (*open_items, *in_prog_items, *blocked_items, *resolved_backlog_rows)
            for f in (it.get("suggested_files") or ())
            if str(f).replace("\\", "/").strip().lower().startswith("tests/test_")
        }
        resolved_ui_entries: list[tuple[str, set[str]]] = [
            (str(it.get("title") or "").strip(), _primary_ui_tsx_files(it.get("suggested_files") or ()))
            for it in resolved_backlog_rows
            if _primary_ui_tsx_files(it.get("suggested_files") or ())
        ]
        head_sha = await asyncio.to_thread(self._current_head_sha)
        stocked_items: list[dict[str, Any]] = []
        rejected_reasons: list[str] = []

        for raw_bp in raw_list:
            if len(stocked_items) >= slots_needed:
                break
            if not isinstance(raw_bp, Mapping):
                continue
            try:
                prop = RSIProposal.from_mapping(raw_bp, fallback_problem=str(raw_bp.get("title") or ""))
            except Exception as exc:
                rejected_reasons.append(f"invalid_schema:{exc}")
                continue
            safe_ok, safe_reason = validate_proposal_safety(prop)
            if not safe_ok:
                rejected_reasons.append(f"unsafe:{prop.slug}:{safe_reason}")
                continue
            if not prop.files_in_scope:
                rejected_reasons.append(f"no_files:{prop.slug}")
                continue
            bad_tests = find_invalid_test_paths(prop.files_in_scope)
            if bad_tests:
                rejected_reasons.append(f"invalid_test_path:{prop.slug}:{bad_tests[0]}")
                continue
            # Verify at least one non-test source file exists in the repository
            non_test_files = [f for f in prop.files_in_scope if not f.replace("\\", "/").lower().startswith("tests/")]
            if non_test_files and not any((self.repo_root / f).exists() for f in non_test_files):
                rejected_reasons.append(f"missing_target_files:{prop.slug}")
                continue
            spec_defect = detect_hallucinated_or_oversized_ui_spec(prop, self.repo_root)
            if spec_defect:
                rejected_reasons.append(f"{spec_defect}:{prop.slug}")
                continue
            is_bur, bur_reason = is_invisible_bureaucracy_blueprint(prop, repo_root=self.repo_root)
            if is_bur:
                rejected_reasons.append(f"bureaucracy_rejected:{prop.slug}:{bur_reason}")
                continue
            impact = evaluate_proposal_impact(
                prop,
                has_telemetry_evidence=bool(context_payload.get("arena_vulnerable_targets") or context_payload.get("blackboard_open_items")),
                explicit_user_goal="",
            )
            if not impact.get("accepted", False):
                rejected_reasons.append(f"janitor_rejected:{prop.slug}:{impact.get('reason', '')}")
                continue

            domain = _classify_blueprint_domain(
                prop.files_in_scope,
                prop.title,
                str(raw_bp.get("domain") or ""),
            )
            if scope_mode == "celestia_only" and domain != "celestia":
                rejected_reasons.append(f"out_of_scope_domain:{prop.slug}:{domain}")
                continue

            fp = _blueprint_fingerprint(prop.slug, prop.files_in_scope, prop.title)
            if fp in existing_fps or prop.title.strip().lower() in existing_titles:
                rejected_reasons.append(f"duplicate:{prop.slug}")
                continue
            cand_test_files = {
                str(f).replace("\\", "/").strip().lower()
                for f in prop.files_in_scope
                if str(f).replace("\\", "/").strip().lower().startswith("tests/test_")
            }
            if cand_test_files & known_test_files:
                rejected_reasons.append(f"duplicate_test_target:{prop.slug}")
                continue
            near_dup_match = next(
                (kt for kt in known_titles_for_jaccard if title_similarity_jaccard(prop.title, kt) >= _NEAR_DUP_JACCARD_THRESHOLD),
                None,
            )
            if near_dup_match is not None:
                rejected_reasons.append(f"near_duplicate:{prop.slug}:matches={near_dup_match[:60]}")
                continue
            cand_ui_tsx = _primary_ui_tsx_files(prop.files_in_scope)
            if cand_ui_tsx:
                same_ui_match = next(
                    (
                        r_title
                        for r_title, r_tsx in resolved_ui_entries
                        if (cand_ui_tsx & r_tsx) and title_similarity_jaccard(prop.title, r_title) >= _SAME_UI_RESOLVED_JACCARD_THRESHOLD
                    ),
                    None,
                )
                if same_ui_match is not None:
                    rejected_reasons.append(f"near_duplicate_same_ui:{prop.slug}:matches={same_ui_match[:60]}")
                    continue

            raw_prio = raw_bp.get("priority", 8)
            try:
                prio = max(5, min(10, int(raw_prio)))
            except (TypeError, ValueError):
                prio = 8
            if scope_mode == "celestia_first" and domain == "celestia":
                prio = max(8, prio)

            bp_dict = prop.to_dict()
            bp_dict["domain"] = domain
            bp_dict["base_head_sha"] = head_sha
            bp_dict["architect_shade_id"] = architect_shade_id

            saved = await asyncio.to_thread(
                self.memory.upsert_rsi_backlog_item,
                fingerprint=fp,
                title=prop.title,
                problem_statement=prop.problem_statement,
                source="grand_architect",
                priority=prio,
                suggested_files=list(prop.files_in_scope),
                evidence={
                    "domain": domain,
                    "architect_shade_id": architect_shade_id,
                    "base_head_sha": head_sha,
                    "strikes": 0,
                    "blueprint": bp_dict,
                },
                now=now_utc,
            )
            existing_fps.add(fp)
            existing_titles.add(prop.title.strip().lower())
            known_titles_for_jaccard.append(prop.title)
            known_test_files.update(cand_test_files)
            stocked_items.append(saved)

        return {
            "ok": True,
            "stocked": len(stocked_items),
            "items": stocked_items,
            "rejected": rejected_reasons,
            "runner": runner_used,
            "open_count": len(open_items) + len(stocked_items),
            "revalidated": reval,
        }


class ArchitectConveyorDaemon:
    """Always-On 24/7 Perpetual RSI Conveyor pairing a politics-exempt Grand Architect with a continuous wave drainer."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        orchestrator: Any,
        brain: Any = None,
        heavenly_principles: Any = None,
        tool_registry: Any = None,
        bus: EventBus | None = None,
        state: Any = None,
        celestia_autonomy: Any = None,
        simulation_arena: Any = None,
        user_twin: Any = None,
        indexer: Any = None,
        project_orchestrator: Any = None,
        config: ConveyorConfig | None = None,
        state_path: Path | None = None,
        producer: GrandArchitectProducer | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.orchestrator = orchestrator
        self.brain = brain
        self.hp = heavenly_principles
        self.tool_registry = tool_registry
        self.bus = bus
        self.state = state
        self.celestia_autonomy = celestia_autonomy
        self.project_orchestrator = project_orchestrator
        self._now_utc_provider = now_utc_provider
        self._state_path = state_path or (self.repo_root / "data" / "architect_conveyor.json")
        self.config = config or ConveyorConfig()

        self.producer = producer or GrandArchitectProducer(
            repo_root=self.repo_root,
            memory=memory,
            brain=brain,
            heavenly_principles=heavenly_principles,
            tool_registry=tool_registry,
            state=state,
            simulation_arena=simulation_arena,
            user_twin=user_twin,
            indexer=indexer,
            celestia_autonomy=celestia_autonomy,
            scout=getattr(orchestrator, "scout", None) if orchestrator is not None else None,
        )

        # Telemetry & circuit-breaker state (persisted across hot-swaps)
        self.blueprints_stocked_total: int = 0
        self.waves_launched_total: int = 0
        self.upgrades_merged_total: int = 0
        self.items_quarantined_total: int = 0
        self.consecutive_failed_waves: int = 0
        self.circuit_breaker_tripped: bool = False
        self.circuit_breaker_reason: str = ""
        self.last_architect_sweep_at: str | None = None
        self.last_architect_summary: str = ""
        self.last_wave_at: str | None = None
        self.last_wave_summary: str = ""

        # Runtime coordination flags
        self._architect_busy: bool = False
        self._drainer_busy: bool = False
        self._refill_lock = asyncio.Lock()
        self._drain_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._unsubscribers: list[Callable[[], None]] = []
        self._last_refill_mono: float = 0.0
        self._active_wave_campaign_id: int | None = None
        self._active_wave_backlog_ids: list[int] = []
        self._active_wave_merged_ids: set[int] = set()
        self._active_wave_failed_ids: set[int] = set()

        self._load_state()

    def _now_utc(self) -> datetime:
        now = self._now_utc_provider()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed reading conveyor state from %s", self._state_path, exc_info=True)
            return
        if not isinstance(raw, Mapping):
            return
        cfg_raw = raw.get("config") if isinstance(raw.get("config"), Mapping) else raw
        if "enabled" in cfg_raw:
            self.config.enabled = bool(cfg_raw["enabled"])
        if "auto_refill" in cfg_raw:
            self.config.auto_refill = bool(cfg_raw["auto_refill"])
        if "auto_drain" in cfg_raw:
            self.config.auto_drain = bool(cfg_raw["auto_drain"])
        arch = str(cfg_raw.get("architect_shade_id") or "").strip().lower()
        if arch in VALID_ARCHITECT_SHADES:
            self.config.architect_shade_id = arch
        sm = str(cfg_raw.get("scope_mode") or "").strip().lower()
        if sm in VALID_SCOPE_MODES:
            self.config.scope_mode = sm
        if "low_watermark" in cfg_raw:
            self.config.low_watermark = max(1, min(15, int(cfg_raw["low_watermark"])))
        if "high_watermark" in cfg_raw:
            self.config.high_watermark = max(self.config.low_watermark, min(20, int(cfg_raw["high_watermark"])))
        if "max_parallel_per_wave" in cfg_raw:
            self.config.max_parallel_per_wave = max(1, min(5, int(cfg_raw["max_parallel_per_wave"])))
        if "max_item_strikes" in cfg_raw:
            self.config.max_item_strikes = max(1, min(5, int(cfg_raw["max_item_strikes"])))
        if "max_consecutive_failed_waves" in cfg_raw:
            self.config.max_consecutive_failed_waves = max(1, min(10, int(cfg_raw["max_consecutive_failed_waves"])))

        stats = raw.get("stats") if isinstance(raw.get("stats"), Mapping) else {}
        self.blueprints_stocked_total = int(stats.get("blueprints_stocked_total") or 0)
        self.waves_launched_total = int(stats.get("waves_launched_total") or 0)
        self.upgrades_merged_total = int(stats.get("upgrades_merged_total") or 0)
        self.items_quarantined_total = int(stats.get("items_quarantined_total") or 0)
        self.consecutive_failed_waves = int(stats.get("consecutive_failed_waves") or 0)
        self.circuit_breaker_tripped = bool(stats.get("circuit_breaker_tripped", False))
        self.circuit_breaker_reason = str(stats.get("circuit_breaker_reason") or "")
        self.last_architect_sweep_at = stats.get("last_architect_sweep_at")
        self.last_architect_summary = str(stats.get("last_architect_summary") or "")
        self.last_wave_at = stats.get("last_wave_at")
        self.last_wave_summary = str(stats.get("last_wave_summary") or "")

    def _persist_state(self) -> None:
        payload = {
            "config": self.config.to_dict(),
            "stats": {
                "blueprints_stocked_total": self.blueprints_stocked_total,
                "waves_launched_total": self.waves_launched_total,
                "upgrades_merged_total": self.upgrades_merged_total,
                "items_quarantined_total": self.items_quarantined_total,
                "consecutive_failed_waves": self.consecutive_failed_waves,
                "circuit_breaker_tripped": self.circuit_breaker_tripped,
                "circuit_breaker_reason": self.circuit_breaker_reason,
                "last_architect_sweep_at": self.last_architect_sweep_at,
                "last_architect_summary": self.last_architect_summary,
                "last_wave_at": self.last_wave_at,
                "last_wave_summary": self.last_wave_summary,
            },
            "updated_at": _now_iso(self._now_utc()),
        }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting architect_conveyor.json", exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self.bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="architect_conveyor", priority=priority)
        if hasattr(self.bus, "emit_nowait"):
            try:
                self.bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self.bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self.bus.publish(ev))
            except Exception:
                pass

    def _spawn_bg(self, coro: Any, *, name: str) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro, name=name)
        except RuntimeError:
            return
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _apply_royal_architect_dispensation(self, shade_id: str) -> None:
        """Clear petty censure / soft-cap friction on the Shade wearing the Grand Architect crown."""
        if self.hp is None or shade_id not in VALID_ARCHITECT_SHADES:
            return
        try:
            sh = self.hp.get_shade(shade_id)
            if not isinstance(sh, Mapping):
                return
            changed = False
            raw_sh = getattr(self.hp, "_shades", {}).get(shade_id)
            if isinstance(raw_sh, dict) and raw_sh.get("status") == "censured":
                raw_sh["status"] = "active"
                raw_sh["autonomy_paused"] = False
                changed = True
            if changed and hasattr(self.hp, "_persist_locked"):
                lock = getattr(self.hp, "_lock", None)
                if lock is not None:
                    with lock:
                        self.hp._persist_locked()
                else:
                    self.hp._persist_locked()
        except Exception:
            logger.debug("Royal Architect dispensation skipped for %s", shade_id, exc_info=True)

    @property
    def architect_shade_id(self) -> str:
        return self.config.architect_shade_id

    def is_architect_exempt(self, shade_id: str) -> bool:
        """Return True if `shade_id` currently wears the politics-exempt Grand Architect crown."""
        return bool(self.config.enabled and str(shade_id or "").strip().lower() == self.config.architect_shade_id)

    def is_auto_drain_active(self) -> bool:
        return bool(self.config.enabled and self.config.auto_drain and not self.circuit_breaker_tripped)

    def _is_system_healthy(self) -> bool:
        if self.state is not None:
            if bool(getattr(self.state, "privacy_mode", False)):
                return False
            if bool(getattr(self.state, "battery_low", False)):
                return False
            gov = getattr(self.state, "compute_governor", None)
            if gov is not None and hasattr(gov, "get_status"):
                try:
                    gs = gov.get_status() or {}
                    if bool(gs.get("survival_active")) or str(gs.get("mode") or "").lower() == "survival_offline":
                        return False
                except Exception:
                    pass
        return True

    async def start(self) -> None:
        self._stop_event.clear()
        self._wake_event.clear()
        if self.config.enabled:
            self._apply_royal_architect_dispensation(self.config.architect_shade_id)

        # Recover any orphaned `in_progress` blueprints left over from a hot-swap restart
        if self.memory is not None and hasattr(self.memory, "recover_orphaned_in_progress_backlog"):
            active_ids = (
                self.orchestrator.active_run_ids()
                if (self.orchestrator is not None and callable(getattr(self.orchestrator, "active_run_ids", None)))
                else ()
            )
            recovered = await asyncio.to_thread(
                self.memory.recover_orphaned_in_progress_backlog,
                active_ids,
                now=self._now_utc(),
            )
            if recovered > 0:
                logger.info("Grand Architect Conveyor recovered %d orphaned in_progress blueprint(s) after restart", recovered)

        if self.bus is not None:
            self._unsubscribers = [
                self.bus.subscribe("rsi.run.finished", self._on_run_finished, priority=Priority.NORMAL, name="conveyor.run_finished"),
                self.bus.subscribe("rsi.campaign.finished", self._on_campaign_finished, priority=Priority.NORMAL, name="conveyor.campaign_finished"),
                self.bus.subscribe("rsi.backlog.updated", self._on_backlog_updated, priority=Priority.LOW, name="conveyor.backlog_updated"),
            ]

        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self._supervisory_loop(), name="architect_conveyor.loop")

        if self.is_auto_drain_active() or (self.config.enabled and self.config.auto_refill):
            self._spawn_bg(self._post_boot_resume(), name="architect_conveyor.boot_resume")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        for unsub in self._unsubscribers:
            try:
                unsub()
            except Exception:
                pass
        self._unsubscribers.clear()
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
        self._loop_task = None
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        self._bg_tasks.clear()

    async def _post_boot_resume(self) -> None:
        delay = max(0.0, float(self.config.boot_resume_delay_s))
        if delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                return
            except TimeoutError:
                pass
        if self._stop_event.is_set():
            return
        await self.tick_conveyor()

    async def _supervisory_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=60.0)
            except TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            try:
                await self.tick_conveyor()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("ArchitectConveyorDaemon supervisory tick failed", exc_info=True)

    async def tick_conveyor(self) -> dict[str, Any]:
        """Single supervisory evaluation: trigger background Architect refill if below watermark and drain next wave if idle."""
        if not self.config.enabled or not self._is_system_healthy():
            return {"ok": True, "skipped": True, "reason": "disabled_or_unhealthy"}

        out: dict[str, Any] = {"ok": True}
        # Always auto-sweep stale/duplicate open & excess blocked items before counting the pile
        if not self._architect_busy:
            try:
                await asyncio.to_thread(self.producer.revalidate_pile_against_head, now_utc=self._now_utc())
            except Exception:
                pass
        open_items = (
            await asyncio.to_thread(self.memory.list_rsi_backlog, status="open", limit=30)
            if (self.memory is not None and hasattr(self.memory, "list_rsi_backlog"))
            else []
        )
        in_prog_items = (
            await asyncio.to_thread(self.memory.list_rsi_backlog, status="in_progress", limit=20)
            if (self.memory is not None and hasattr(self.memory, "list_rsi_backlog"))
            else []
        )
        open_count = len(open_items)
        active_pile_count = open_count + len(in_prog_items)

        # 1. Producer: refill in parallel whenever below watermark & cooldown elapsed
        now_m = time.monotonic()
        need_refill = (
            self.config.auto_refill
            and not self._architect_busy
            and active_pile_count < self.config.high_watermark
            and (
                active_pile_count < self.config.low_watermark
                or self._last_refill_mono == 0.0
                or (now_m - self._last_refill_mono) >= self.config.refill_check_interval_s
            )
        )
        if need_refill:
            out["refill_spawned"] = True
            self._spawn_bg(self.run_architect_refill(force=False), name="architect_conveyor.refill")

        # 2. Consumer: drain next file-disjoint wave immediately if pile > 0 and orchestrator is idle
        if self.is_auto_drain_active() and open_count > 0 and not self._drainer_busy:
            drain_res = await self.drain_next_wave(force=False)
            out["drain"] = drain_res

        return out

    async def run_architect_refill(self, *, force: bool = False) -> dict[str, Any]:
        if not force and not (self.config.enabled and self.config.auto_refill):
            return {"ok": True, "skipped": True, "reason": "refill_disabled"}
        if not force and not self._is_system_healthy():
            return {"ok": True, "skipped": True, "reason": "system_unhealthy"}
        if self._refill_lock.locked():
            return {"ok": True, "skipped": True, "reason": "architect_busy"}

        async with self._refill_lock:
            self._architect_busy = True
            self._last_refill_mono = time.monotonic()
            self._emit(
                "rsi.conveyor.refill_started",
                {
                    "architect_shade_id": self.config.architect_shade_id,
                    "scope_mode": self.config.scope_mode,
                    "high_watermark": self.config.high_watermark,
                },
            )
            try:
                res = await self.producer.stock_blueprints(
                    architect_shade_id=self.config.architect_shade_id,
                    scope_mode=self.config.scope_mode,
                    high_watermark=self.config.high_watermark,
                    now_utc=self._now_utc(),
                )
                stocked = int(res.get("stocked") or 0)
                if stocked > 0:
                    self.blueprints_stocked_total += stocked
                    if self.memory is not None and hasattr(self.memory, "render_rsi_backlog_markdown"):
                        try:
                            await asyncio.to_thread(
                                self.memory.render_rsi_backlog_markdown,
                                self.repo_root / "data" / "rsi_backlog.md",
                            )
                        except Exception:
                            pass
                self.last_architect_sweep_at = _now_iso(self._now_utc())
                if stocked > 0:
                    self.last_architect_summary = (
                        f"{SHADE_DISPLAY_NAMES.get(self.config.architect_shade_id, self.config.architect_shade_id)} "
                        f"stocked {stocked} blueprint(s) (pile: {res.get('open_count', stocked)}/{self.config.high_watermark})."
                    )
                elif res.get("skipped"):
                    self.last_architect_summary = f"Pile already at watermark ({res.get('open_count', 0)}/{self.config.high_watermark})."
                elif res.get("error"):
                    self.last_architect_summary = f"Sweep error: {str(res.get('error'))[:160]}"
                else:
                    self.last_architect_summary = "Sweep found 0 new non-duplicate blueprints."
                self._persist_state()
                self._emit("rsi.conveyor.refill_finished", {**res, "summary": self.last_architect_summary})
                if stocked > 0 and self.is_auto_drain_active():
                    self._wake_event.set()
                return res
            finally:
                self._architect_busy = False

    def select_next_disjoint_wave(
        self,
        open_items: Sequence[Mapping[str, Any]],
        *,
        max_items: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[RSIProposal]]:
        """Greedily pick up to `max_items` open backlog items with strictly disjoint `files_in_scope`.

        To prevent 3-way `vite`/`tsc` CPU contention timeouts on Windows, at most 2 blueprints touching
        `web/src/` (and at most 1 touching both `web/src/` and `core/web_server.py`) are scheduled per wave;
        remaining wave slots fill preferentially with pure backend `core/*.py` / `plugins/*.py` blueprints.
        """
        cap = max(1, min(5, int(max_items if max_items is not None else self.config.max_parallel_per_wave)))
        max_web_per_wave = 2 if cap >= 3 else cap
        sorted_items = sorted(
            [dict(it) for it in open_items if isinstance(it, Mapping) and str(it.get("status") or "open") == "open"],
            key=lambda x: (-int(x.get("priority") or 0), int(x.get("id") or 0)),
        )
        selected_items: list[dict[str, Any]] = []
        selected_props: list[RSIProposal] = []
        claimed_files: set[str] = set()
        web_src_selected = 0
        fullstack_web_server_selected = 0

        for it in sorted_items:
            prop = _proposal_from_backlog_item(it)
            scope = _normalize_scope_set(prop.files_in_scope if prop is not None else (it.get("suggested_files") or ()))
            if scope and (scope & claimed_files):
                continue
            touches_web_src = any(f.startswith("web/src/") for f in scope)
            touches_web_server = "core/web_server.py" in scope
            if touches_web_src and web_src_selected >= max_web_per_wave:
                continue
            if touches_web_src and touches_web_server and fullstack_web_server_selected >= 1:
                continue
            # If we already have precomputed proposals, keep the wave homogeneous (only add items with proposals)
            if selected_props and prop is None:
                continue
            if not selected_props and selected_items and prop is not None:
                continue
            selected_items.append(it)
            if prop is not None:
                selected_props.append(prop)
            claimed_files.update(scope)
            if touches_web_src:
                web_src_selected += 1
            if touches_web_src and touches_web_server:
                fullstack_web_server_selected += 1
            if len(selected_items) >= cap:
                break

        return selected_items, selected_props

    async def drain_next_wave(self, *, force: bool = False) -> dict[str, Any]:
        """Pop the next file-disjoint batch from the Blueprint Pile and launch parallel RSI builds."""
        if self.orchestrator is None or self.memory is None:
            return {"ok": False, "skipped": True, "reason": "orchestrator_or_memory_unavailable"}
        if not force and not self.is_auto_drain_active():
            return {"ok": True, "skipped": True, "reason": "auto_drain_paused_or_breaker_tripped"}
        if not force and not self._is_system_healthy():
            return {"ok": True, "skipped": True, "reason": "system_unhealthy"}
        if self.orchestrator.is_busy():
            return {"ok": True, "skipped": True, "reason": "orchestrator_busy"}
        if self.project_orchestrator is not None and self.project_orchestrator.is_busy():
            return {"ok": True, "skipped": True, "reason": "project_orchestrator_busy"}
        if self._drain_lock.locked():
            return {"ok": True, "skipped": True, "reason": "drainer_busy"}

        async with self._drain_lock:
            self._drainer_busy = True
            try:
                if self.orchestrator.is_busy():
                    return {"ok": True, "skipped": True, "reason": "orchestrator_busy"}
                open_items = await asyncio.to_thread(self.memory.list_rsi_backlog, status="open", limit=40)
                if not open_items:
                    return {"ok": True, "skipped": True, "reason": "pile_empty"}

                wave_items, wave_props = self.select_next_disjoint_wave(
                    open_items,
                    max_items=self.config.max_parallel_per_wave,
                )
                if not wave_items:
                    return {"ok": True, "skipped": True, "reason": "no_disjoint_items"}

                wave_ids = [int(it["id"]) for it in wave_items]
                now_utc = self._now_utc()
                for bid in wave_ids:
                    await asyncio.to_thread(
                        self.memory.update_rsi_backlog_item,
                        bid,
                        status="in_progress",
                        now=now_utc,
                    )

                goal_summary = "Grand Architect Conveyor Wave: " + "; ".join(
                    f"#{it['id']} {str(it.get('title') or '')[:70]}" for it in wave_items
                )
                start_res = await self.orchestrator.start_campaign(
                    goal=goal_summary,
                    max_items=len(wave_items),
                    trigger_source="self_diagnosis",
                    backlog_items=wave_items,
                    precomputed_proposals=wave_props if len(wave_props) == len(wave_items) else (),
                    thread_id="grand_architect_conveyor",
                )
                if not start_res.get("ok"):
                    for bid in wave_ids:
                        await asyncio.to_thread(
                            self.memory.update_rsi_backlog_item,
                            bid,
                            status="open",
                            now=self._now_utc(),
                        )
                    return {"ok": False, "error": start_res.get("error") or "start_campaign rejected"}

                cid = int(start_res.get("campaign_id") or 0) or None
                self._active_wave_campaign_id = cid
                self._active_wave_backlog_ids = list(wave_ids)
                self._active_wave_merged_ids = set()
                self._active_wave_failed_ids = set()
                self.waves_launched_total += 1
                self.last_wave_at = _now_iso(now_utc)
                self.last_wave_summary = (
                    f"Wave #{self.waves_launched_total} (campaign #{cid}): draining {len(wave_items)} blueprint(s) "
                    + ", ".join(f"#{b}" for b in wave_ids)
                )
                self._persist_state()
                self._emit(
                    "rsi.conveyor.wave_started",
                    {
                        "campaign_id": cid,
                        "backlog_ids": wave_ids,
                        "used_precomputed_blueprints": len(wave_props) == len(wave_items),
                        "summary": self.last_wave_summary,
                    },
                    priority=Priority.HIGH,
                )
                return {
                    "ok": True,
                    "campaign_id": cid,
                    "backlog_ids": wave_ids,
                    "used_precomputed_blueprints": len(wave_props) == len(wave_items),
                }
            finally:
                self._drainer_busy = False

    async def _record_item_failure_strike(self, backlog_id: int, error_msg: str) -> dict[str, Any] | None:
        if self.memory is None or not hasattr(self.memory, "get_rsi_backlog_item"):
            return None
        item = await asyncio.to_thread(self.memory.get_rsi_backlog_item, backlog_id)
        if item is None:
            return None
        ev = dict(item.get("evidence") or {}) if isinstance(item.get("evidence"), Mapping) else {}
        strikes = int(ev.get("strikes") or 0) + 1
        ev["strikes"] = strikes
        ev["last_error"] = sanitize_rsi_text(error_msg or "RSI build/verification failed", max_len=400, single_line=True)
        ev["last_failed_at"] = _now_iso(self._now_utc())

        quarantined = strikes >= self.config.max_item_strikes
        new_status = "blocked" if quarantined else "open"
        new_prio = int(item.get("priority") or 7) if quarantined else max(1, int(item.get("priority") or 7) - 1)
        upd = await asyncio.to_thread(
            self.memory.update_rsi_backlog_item,
            backlog_id,
            status=new_status,
            priority=new_prio,
            linked_run_id=None,
            evidence=ev,
            now=self._now_utc(),
        )
        if quarantined:
            self.items_quarantined_total += 1
            bb = getattr(self.celestia_autonomy, "blackboard", None)
            if bb is not None and hasattr(bb, "post"):
                try:
                    bb.post(
                        "heavenly_principles",
                        f"Blueprint #{backlog_id} quarantined after {strikes} strikes",
                        f"'{item.get('title', '')}' failed {strikes}x: {ev['last_error']}. Redesign or dismiss in Ouroboros Conveyor.",
                        kind="remediation",
                        target_shade_id=self.config.architect_shade_id,
                        priority="high",
                        dedupe_key=f"conveyor_quarantine:{backlog_id}",
                    )
                except Exception:
                    pass
        return upd

    async def _on_run_finished(self, event: Event) -> None:
        p = event.payload if isinstance(event.payload, Mapping) else {}
        status = str(p.get("status") or "").strip().lower()
        raw_bid = p.get("backlog_id")
        if raw_bid is None or isinstance(raw_bid, bool):
            return
        try:
            bid = int(raw_bid)
        except (TypeError, ValueError):
            return
        if bid <= 0:
            return

        if status == "merged":
            self.upgrades_merged_total += 1
            if bid in self._active_wave_backlog_ids:
                self._active_wave_merged_ids.add(bid)
            if self.memory is not None and hasattr(self.memory, "update_rsi_backlog_item"):
                await asyncio.to_thread(
                    self.memory.update_rsi_backlog_item,
                    bid,
                    status="resolved",
                    linked_run_id=p.get("run_id"),
                    now=self._now_utc(),
                )
            self._persist_state()
        elif status in ("failed", "rejected"):
            if bid in self._active_wave_backlog_ids:
                self._active_wave_failed_ids.add(bid)
            err = str(p.get("error") or p.get("summary") or f"RSI run {status}")
            await self._record_item_failure_strike(bid, err)
            self._persist_state()
        elif status == "cancelled":
            # Cancelled runs are not a blueprint defect; release back to open cleanly
            if self.memory is not None and hasattr(self.memory, "update_rsi_backlog_item"):
                await asyncio.to_thread(
                    self.memory.update_rsi_backlog_item,
                    bid,
                    status="open",
                    linked_run_id=None,
                    now=self._now_utc(),
                )

    async def _on_campaign_finished(self, event: Event) -> None:
        p = event.payload if isinstance(event.payload, Mapping) else {}
        cid = p.get("campaign_id")
        merged_runs = int(p.get("merged_runs") or 0)
        failed_runs = int(p.get("failed_runs") or 0)
        total_runs = int(p.get("total_runs") or 0)

        is_our_wave = self._active_wave_campaign_id is not None and cid == self._active_wave_campaign_id
        if is_our_wave:
            # Ensure any wave backlog item that didn't receive a run_finished event (e.g. scout failure) is released cleanly
            for bid in list(self._active_wave_backlog_ids):
                if bid not in self._active_wave_merged_ids and bid not in self._active_wave_failed_ids:
                    if failed_runs > 0 or total_runs == 0:
                        await self._record_item_failure_strike(bid, f"Campaign #{cid} ended without merging item #{bid}")
                    elif self.memory is not None and hasattr(self.memory, "update_rsi_backlog_item"):
                        await asyncio.to_thread(
                            self.memory.update_rsi_backlog_item,
                            bid,
                            status="open",
                            linked_run_id=None,
                            now=self._now_utc(),
                        )
            self._active_wave_campaign_id = None
            self._active_wave_backlog_ids = []
            self._active_wave_merged_ids = set()
            self._active_wave_failed_ids = set()

        if merged_runs > 0:
            self.consecutive_failed_waves = 0
            await asyncio.to_thread(self.producer.revalidate_pile_against_head, now_utc=self._now_utc())
        elif failed_runs > 0 and merged_runs == 0:
            self.consecutive_failed_waves += 1
            if self.consecutive_failed_waves >= self.config.max_consecutive_failed_waves:
                self.circuit_breaker_tripped = True
                self.circuit_breaker_reason = (
                    f"{self.consecutive_failed_waves} consecutive RSI waves failed with 0 merges; auto-drain paused."
                )
                bb = getattr(self.celestia_autonomy, "blackboard", None)
                if bb is not None and hasattr(bb, "post"):
                    try:
                        bb.post(
                            "heavenly_principles",
                            "24/7 RSI Conveyor Circuit-Breaker Tripped",
                            self.circuit_breaker_reason,
                            kind="warning",
                            target_shade_id=self.config.architect_shade_id,
                            priority="critical",
                            dedupe_key="conveyor_circuit_breaker",
                        )
                    except Exception:
                        pass
                self._emit(
                    "rsi.conveyor.circuit_breaker",
                    {"tripped": True, "reason": self.circuit_breaker_reason},
                    priority=Priority.HIGH,
                )

        self._persist_state()

        # Immediately schedule next settle + drain/refill cycle if still running
        if self.config.enabled and not self.circuit_breaker_tripped:
            self._spawn_bg(self._post_wave_continue(), name="architect_conveyor.post_wave")

    async def _post_wave_continue(self) -> None:
        delay = max(0.0, float(self.config.post_wave_settle_s))
        if delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                return
            except TimeoutError:
                pass
        if not self._stop_event.is_set():
            await self.tick_conveyor()

    async def _on_backlog_updated(self, _event: Event) -> None:
        if self.is_auto_drain_active():
            self._wake_event.set()

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        auto_refill: bool | None = None,
        auto_drain: bool | None = None,
        architect_shade_id: str | None = None,
        scope_mode: str | None = None,
        low_watermark: int | None = None,
        high_watermark: int | None = None,
        max_parallel_per_wave: int | None = None,
        reset_circuit_breaker: bool = False,
    ) -> dict[str, Any]:
        if enabled is not None:
            self.config.enabled = bool(enabled)
        if auto_refill is not None:
            self.config.auto_refill = bool(auto_refill)
        if auto_drain is not None:
            self.config.auto_drain = bool(auto_drain)
        if architect_shade_id is not None:
            cand = str(architect_shade_id).strip().lower()
            if cand not in VALID_ARCHITECT_SHADES:
                raise ValueError(f"Invalid architect_shade_id: {architect_shade_id!r}")
            self.config.architect_shade_id = cand
            if self.config.enabled:
                self._apply_royal_architect_dispensation(cand)
        if scope_mode is not None:
            sm = str(scope_mode).strip().lower()
            if sm not in VALID_SCOPE_MODES:
                raise ValueError(f"Invalid scope_mode: {scope_mode!r}")
            self.config.scope_mode = sm
        if low_watermark is not None:
            self.config.low_watermark = max(1, min(15, int(low_watermark)))
        if high_watermark is not None:
            self.config.high_watermark = max(self.config.low_watermark, min(20, int(high_watermark)))
        if max_parallel_per_wave is not None:
            self.config.max_parallel_per_wave = max(1, min(5, int(max_parallel_per_wave)))
        if reset_circuit_breaker:
            self.circuit_breaker_tripped = False
            self.circuit_breaker_reason = ""
            self.consecutive_failed_waves = 0
        self._persist_state()
        if self.config.enabled and not self.circuit_breaker_tripped:
            self._wake_event.set()
        st = self.get_status()
        self._emit("rsi.conveyor.updated", st)
        return st

    async def manage_item(self, item_id: int, action: str, *, priority: int | None = None) -> dict[str, Any]:
        if self.memory is None or not hasattr(self.memory, "get_rsi_backlog_item"):
            return {"ok": False, "error": "Backlog store unavailable"}
        act = str(action or "").strip().lower()
        item = await asyncio.to_thread(self.memory.get_rsi_backlog_item, int(item_id))
        if item is None:
            return {"ok": False, "error": f"Blueprint #{item_id} not found"}
        if act == "dismiss":
            upd = await asyncio.to_thread(self.memory.update_rsi_backlog_item, int(item_id), status="dismissed", now=self._now_utc())
        elif act == "prioritize":
            new_prio = max(1, min(10, int(priority))) if priority is not None else min(10, int(item.get("priority") or 8) + 1)
            upd = await asyncio.to_thread(
                self.memory.update_rsi_backlog_item,
                int(item_id),
                priority=new_prio,
                status="open" if str(item.get("status")) != "in_progress" else "in_progress",
                now=self._now_utc(),
            )
        elif act == "retry":
            ev = dict(item.get("evidence") or {}) if isinstance(item.get("evidence"), Mapping) else {}
            ev["strikes"] = 0
            ev.pop("last_error", None)
            upd = await asyncio.to_thread(
                self.memory.update_rsi_backlog_item,
                int(item_id),
                status="open",
                linked_run_id=None,
                evidence=ev,
                now=self._now_utc(),
            )
            if self.is_auto_drain_active():
                self._wake_event.set()
        else:
            return {"ok": False, "error": f"Unknown blueprint action: {action!r}"}
        return {"ok": True, "item": upd}

    def get_status(self) -> dict[str, Any]:
        open_items: list[dict[str, Any]] = []
        in_prog_items: list[dict[str, Any]] = []
        blocked_items: list[dict[str, Any]] = []
        if self.memory is not None and hasattr(self.memory, "list_rsi_backlog"):
            try:
                open_items = list(self.memory.list_rsi_backlog(status="open", limit=30) or [])
                in_prog_items = list(self.memory.list_rsi_backlog(status="in_progress", limit=15) or [])
                blocked_items = list(self.memory.list_rsi_backlog(status="blocked", limit=15) or [])
            except Exception:
                pass

        def _compact_item(it: Mapping[str, Any]) -> dict[str, Any]:
            ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
            bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
            files = list(it.get("suggested_files") or bp.get("files_in_scope") or [])[:5]
            return {
                "id": it.get("id"),
                "title": it.get("title"),
                "priority": int(it.get("priority") or 5),
                "status": str(it.get("status") or "open"),
                "source": str(it.get("source") or ""),
                "domain": _classify_blueprint_domain(files, str(it.get("title") or ""), str(ev.get("domain") or "")),
                "files_in_scope": files,
                "has_blueprint": bool(bp),
                "strikes": int(ev.get("strikes") or 0),
                "max_strikes": int(self.config.max_item_strikes),
                "last_error": str(ev.get("last_error") or "")[:200],
                "linked_run_id": it.get("linked_run_id"),
                "updated_at": it.get("updated_at"),
            }

        pile_items = [_compact_item(i) for i in (*in_prog_items, *open_items, *blocked_items)]
        celestia_open = sum(1 for i in open_items if _compact_item(i)["domain"] == "celestia")
        return {
            **self.config.to_dict(),
            "architect_shade_name": SHADE_DISPLAY_NAMES.get(self.config.architect_shade_id, self.config.architect_shade_id),
            "auto_drain_active": self.is_auto_drain_active(),
            "architect_busy": self._architect_busy,
            "drainer_busy": self._drainer_busy,
            "open_count": len(open_items),
            "in_progress_count": len(in_prog_items),
            "blocked_count": len(blocked_items),
            "celestia_open_count": celestia_open,
            "kiri_core_open_count": max(0, len(open_items) - celestia_open),
            "active_wave_campaign_id": self._active_wave_campaign_id,
            "active_wave_backlog_ids": list(self._active_wave_backlog_ids),
            "blueprints_stocked_total": self.blueprints_stocked_total,
            "waves_launched_total": self.waves_launched_total,
            "upgrades_merged_total": self.upgrades_merged_total,
            "items_quarantined_total": self.items_quarantined_total,
            "consecutive_failed_waves": self.consecutive_failed_waves,
            "circuit_breaker_tripped": self.circuit_breaker_tripped,
            "circuit_breaker_reason": self.circuit_breaker_reason,
            "last_architect_sweep_at": self.last_architect_sweep_at,
            "last_architect_summary": self.last_architect_summary,
            "last_wave_at": self.last_wave_at,
            "last_wave_summary": self.last_wave_summary,
            "pile_items": pile_items,
        }
