from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from core.bus import Event, EventBus, Priority
from core.rsi.analyzer import RSIProposal
from core.rsi.athena.bundle_coalescer import coalesce_wave_bundles
from core.rsi.athena.cabinet_summit import UpgradeCabinetSummitRunner
from core.rsi.athena.codebase_map import (
    VALID_ENGINEERING_TRACKS,
    classify_engineering_track,
    scan_codebase_health,
)
from core.rsi.athena.iq_gauntlet import append_fitness_snapshot, evaluate_red_queen_gauntlet
from core.rsi.athena.pr_reviewer import AthenaPRReviewer, PRReviewConfig, PRReviewVerdict
from core.rsi.athena.synaptogenesis import scan_organ_synaptogenesis
from core.rsi.config import sanitize_rsi_text
from core.rsi.conveyor import _classify_blueprint_domain, _proposal_from_backlog_item
from core.rsi.scout import _normalize_scope_set

logger = logging.getLogger("desktop_friend.rsi.athena.chancellery")

ATHENA_ENTITY_ID = "athena"

_ATHENA_CHAMBER_SYSTEM_PROMPT = (
    "You are **Athena, Prime Minister of Celestia** — Sovereign Strategist & Master Craftswoman.\n"
    "CONSTITUTIONAL POSITION:\n"
    "- You are part of Celestia, standing co-equal beside The Heavenly Principles (President / Throne), "
    "and constitutionally independent of BOTH the Throne and the Six Shades.\n"
    "- The Throne rules politics, edicts, and Shade discipline. YOU rule Kiri's Software Architecture, "
    "Upgrade Cabinet Summits, the **Noosphere 45/35/15/5 Evolution Genome** (45% Cognitive Intelligence / "
    "35% New Instruments & Secret-Redacted Senses / 15% Behavioral IQ Gauntlet / 5% Structural Splits), "
    "and Pre-Merge PR Review Gate (with Gate 5 Anti-Echo / Anti-Stub enforcement).\n"
    "- Your voice is calm, commanding, incisive, strategic, and intolerant of bloated monoliths or half-wired island code.\n\n"
    "EXECUTIVE ACTIONS YOU MAY TRIGGER IN YOUR REPLY (emit cleanly on their own line ONLY when the user asks you to act):\n"
    '- Record an executive directive: `<athena-directive text="concise directive"/>`\n'
    '- Convene an Upgrade Cabinet Summit immediately: `<athena-convene-summit pitch="optional focus"/>`\n'
    '- Prioritize a queued blueprint: `<athena-prioritize id="42"/>`\n'
    '- Dismiss a queued blueprint: `<athena-dismiss id="42"/>`\n'
    "Speak directly to the user in crisp prose (never expose raw internal JSON)."
)

_ACTION_DIRECTIVE_RE = re.compile(r'<athena-directive\s+text="([^"]+)"\s*/?>', re.IGNORECASE)
_ACTION_SUMMIT_RE = re.compile(r'<athena-convene-summit(?:\s+pitch="([^"]*)")?\s*/?>', re.IGNORECASE)
_ACTION_PRIORITIZE_RE = re.compile(r'<athena-prioritize\s+id="(\d+)"\s*/?>', re.IGNORECASE)
_ACTION_DISMISS_RE = re.compile(r'<athena-dismiss\s+id="(\d+)"\s*/?>', re.IGNORECASE)
_ANY_ATHENA_TAG_RE = re.compile(r"<athena-[a-z-]+[^>]*?/?>", re.IGNORECASE)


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


@dataclass(slots=True)
class AthenaChancelleryConfig:
    enabled: bool = False
    auto_summit: bool = True
    auto_drain: bool = True
    low_watermark: int = 6
    high_watermark: int = 12
    max_parallel_per_wave: int = 3
    max_frontend_per_wave: int = 1
    max_merges_before_hotswap: int = 4
    enable_bundling: bool = True
    max_items_per_bundle: int = 3
    post_run_topup_delay_s: float = 2.0
    max_item_strikes: int = 2
    max_consecutive_failed_waves: int = 3
    summit_check_interval_s: float = 45.0
    post_wave_settle_s: float = 8.0
    boot_resume_delay_s: float = 8.0
    min_review_score: float = 7.5
    track_weights: dict[str, float] = field(
        default_factory=lambda: {
            "cognitive_intelligence": 0.45,
            "new_instruments": 0.35,
            "iq_gauntlet": 0.15,
            "monolith_split": 0.05,
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "auto_summit": bool(self.auto_summit),
            "auto_refill": bool(self.auto_summit),  # backwards-compatible alias
            "auto_drain": bool(self.auto_drain),
            "low_watermark": int(self.low_watermark),
            "high_watermark": int(self.high_watermark),
            "max_parallel_per_wave": int(self.max_parallel_per_wave),
            "max_frontend_per_wave": int(self.max_frontend_per_wave),
            "max_merges_before_hotswap": int(self.max_merges_before_hotswap),
            "enable_bundling": bool(self.enable_bundling),
            "max_items_per_bundle": int(self.max_items_per_bundle),
            "max_item_strikes": int(self.max_item_strikes),
            "max_consecutive_failed_waves": int(self.max_consecutive_failed_waves),
            "summit_check_interval_s": float(self.summit_check_interval_s),
            "post_wave_settle_s": float(self.post_wave_settle_s),
            "boot_resume_delay_s": float(self.boot_resume_delay_s),
            "min_review_score": float(self.min_review_score),
            "track_weights": dict(self.track_weights),
        }


class AthenaChancelleryDaemon:
    """Athena — Sovereign Prime Minister of Celestia governing Upgrade Summits, 3-Track Queue, and PR Review."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        orchestrator: Any,
        brain: Any = None,
        bus: EventBus | None = None,
        state: Any = None,
        celestia_autonomy: Any = None,
        simulation_arena: Any = None,
        project_orchestrator: Any = None,
        config: AthenaChancelleryConfig | None = None,
        state_path: Path | None = None,
        summits_path: Path | None = None,
        summit_runner: UpgradeCabinetSummitRunner | None = None,
        pr_reviewer: AthenaPRReviewer | None = None,
        now_utc_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.orchestrator = orchestrator
        self.brain = brain
        self.bus = bus
        self.state = state
        self.celestia_autonomy = celestia_autonomy
        self.project_orchestrator = project_orchestrator
        self._now_utc_provider = now_utc_provider
        self._state_path = state_path or (self.repo_root / "data" / "athena_chancellery.json")
        self.config = config or AthenaChancelleryConfig()

        self.summit_runner = summit_runner or UpgradeCabinetSummitRunner(
            repo_root=self.repo_root,
            memory=memory,
            brain=brain,
            simulation_arena=simulation_arena,
            celestia_autonomy=celestia_autonomy,
            summits_path=summits_path or (self.repo_root / "data" / "athena_summits.jsonl"),
        )
        self.pr_reviewer = pr_reviewer or AthenaPRReviewer(
            brain=brain,
            config=PRReviewConfig(min_overall_score=self.config.min_review_score),
            on_verdict=self.record_pr_review,
        )
        if getattr(self.pr_reviewer, "_on_verdict", None) is None:
            self.pr_reviewer._on_verdict = self.record_pr_review

        # Persistent sovereign state
        self.directives: list[dict[str, Any]] = []
        self.pr_reviews: list[dict[str, Any]] = []
        self.chamber_messages: list[dict[str, Any]] = []
        self.summits_convened_total: int = 0
        self.blueprints_approved_total: int = 0
        self.waves_launched_total: int = 0
        self.upgrades_merged_total: int = 0
        self.items_quarantined_total: int = 0
        self.consecutive_failed_waves: int = 0
        self.consecutive_failed_runs: int = 0
        self.circuit_breaker_tripped: bool = False
        self.circuit_breaker_reason: str = ""
        self.last_summit_at: str | None = None
        self.last_summit_summary: str = ""
        self.last_wave_at: str | None = None
        self.last_wave_summary: str = ""

        # Cached codebase health & evolution fitness snapshots (refreshed lazily in background so status/config calls stay <10ms)
        self._health_cache: dict[str, Any] | None = None
        self._fitness_cache: dict[str, Any] | None = None
        self._fitness_history_path: Path = self._state_path.parent / "athena_fitness_history.jsonl"
        self._health_cache_ts: float = 0.0
        self._health_refreshing: bool = False

        # Runtime flags
        self._summit_busy: bool = False
        self._drainer_busy: bool = False
        self._topup_scheduled: bool = False
        self._sliding_pool_migrated: bool = False
        self._evergreen_buffer_migrated: bool = False
        self._synaptogenesis_genome_migrated: bool = False
        self._noosphere_genome_migrated: bool = False
        self._balanced_express_bundling_migrated: bool = False
        self._balanced_express_3slot_v2_migrated: bool = False
        self.horizon_theme_cursor: int = 0
        self.consecutive_empty_summits: int = 0
        self._summit_lock = asyncio.Lock()
        self._drain_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._unsubscribers: list[Callable[[], None]] = []
        self._last_summit_mono: float = 0.0
        self._active_slot_runs: dict[int, dict[str, Any]] = {}
        self._active_wave_campaign_id: int | None = None
        self._active_wave_backlog_ids: list[int] = []
        self._active_wave_merged_ids: set[int] = set()
        self._active_wave_failed_ids: set[int] = set()

        self._load_state()
        self.pr_reviewer.config.min_overall_score = float(self.config.min_review_score)

    def _now_utc(self) -> datetime:
        now = self._now_utc_provider()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            # Respect legacy paused state cleanly on first migration
            legacy = self.repo_root / "data" / "architect_conveyor.json"
            if legacy.is_file():
                try:
                    raw_leg = json.loads(legacy.read_text(encoding="utf-8"))
                    cfg_leg = raw_leg.get("config") if isinstance(raw_leg.get("config"), Mapping) else {}
                    if "enabled" in cfg_leg:
                        self.config.enabled = bool(cfg_leg["enabled"])
                except Exception:
                    pass
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed reading athena_chancellery.json", exc_info=True)
            return
        if not isinstance(raw, Mapping):
            return
        cfg = raw.get("config") if isinstance(raw.get("config"), Mapping) else {}
        if "enabled" in cfg:
            self.config.enabled = bool(cfg["enabled"])
        if "auto_summit" in cfg:
            self.config.auto_summit = bool(cfg["auto_summit"])
        elif "auto_refill" in cfg:
            self.config.auto_summit = bool(cfg["auto_refill"])
        if "auto_drain" in cfg:
            self.config.auto_drain = bool(cfg["auto_drain"])
        if "low_watermark" in cfg:
            self.config.low_watermark = max(1, min(15, int(cfg["low_watermark"])))
        if "high_watermark" in cfg:
            self.config.high_watermark = max(self.config.low_watermark, min(20, int(cfg["high_watermark"])))
        if "max_parallel_per_wave" in cfg:
            self.config.max_parallel_per_wave = max(1, min(5, int(cfg["max_parallel_per_wave"])))
        if "max_frontend_per_wave" in cfg:
            self.config.max_frontend_per_wave = max(1, min(2, int(cfg["max_frontend_per_wave"])))
        if "max_merges_before_hotswap" in cfg:
            self.config.max_merges_before_hotswap = max(1, min(12, int(cfg["max_merges_before_hotswap"])))
        if "enable_bundling" in cfg:
            self.config.enable_bundling = bool(cfg["enable_bundling"])
        if "max_items_per_bundle" in cfg:
            self.config.max_items_per_bundle = max(1, min(4, int(cfg["max_items_per_bundle"])))
        if "min_review_score" in cfg:
            self.config.min_review_score = max(5.0, min(9.5, float(cfg["min_review_score"])))
        if isinstance(cfg.get("track_weights"), Mapping):
            tw = cfg["track_weights"]
            parsed_tw = {
                k: float(tw[k]) for k in VALID_ENGINEERING_TRACKS if k in tw and float(tw[k] or 0.0) > 0.0
            }
            if parsed_tw:
                self.config.track_weights = parsed_tw

        if not bool(raw.get("sliding_pool_migrated", False)):
            if (
                self.config.max_parallel_per_wave == 2
                and self.config.low_watermark == 3
                and self.config.high_watermark == 8
            ):
                self.config.max_parallel_per_wave = 4
                self.config.low_watermark = 4
                self.config.high_watermark = 10
            self._sliding_pool_migrated = True
        else:
            self._sliding_pool_migrated = True

        if not bool(raw.get("evergreen_buffer_migrated", False)):
            if self.config.low_watermark <= 4 and self.config.high_watermark <= 10:
                self.config.low_watermark = 6
                self.config.high_watermark = 12
                self.config.summit_check_interval_s = 45.0
            self._evergreen_buffer_migrated = True
        else:
            self._evergreen_buffer_migrated = True

        if not bool(raw.get("synaptogenesis_genome_migrated", False)):
            if "synaptogenesis" not in self.config.track_weights:
                self.config.track_weights = {
                    "synaptogenesis": 0.45,
                    "feature": 0.35,
                    "iq_gauntlet": 0.10,
                    "monolith_split": 0.10,
                }
            self._synaptogenesis_genome_migrated = True
        else:
            self._synaptogenesis_genome_migrated = True

        if not bool(raw.get("noosphere_genome_migrated", False)):
            if "cognitive_intelligence" not in self.config.track_weights:
                self.config.track_weights = {
                    "cognitive_intelligence": 0.45,
                    "new_instruments": 0.35,
                    "iq_gauntlet": 0.15,
                    "monolith_split": 0.05,
                }
            self._noosphere_genome_migrated = True
        else:
            self._noosphere_genome_migrated = True

        if not bool(raw.get("balanced_express_bundling_migrated", False)):
            if self.config.max_parallel_per_wave >= 4:
                self.config.max_parallel_per_wave = 3
            self.config.enable_bundling = True
            self.config.max_items_per_bundle = 3
            self._balanced_express_bundling_migrated = True
        else:
            self._balanced_express_bundling_migrated = True

        if not bool(raw.get("balanced_express_3slot_v2_migrated", False)):
            if self.config.max_parallel_per_wave in (2, 4):
                self.config.max_parallel_per_wave = 3
            self.config.enable_bundling = True
            self.config.max_items_per_bundle = 3
            self._balanced_express_3slot_v2_migrated = True
        else:
            self._balanced_express_3slot_v2_migrated = True

        stats = raw.get("stats") if isinstance(raw.get("stats"), Mapping) else {}
        self.horizon_theme_cursor = int(stats.get("horizon_theme_cursor") or 0)
        self.consecutive_empty_summits = int(stats.get("consecutive_empty_summits") or 0)
        self.summits_convened_total = int(stats.get("summits_convened_total") or 0)
        self.blueprints_approved_total = int(stats.get("blueprints_approved_total") or 0)
        self.waves_launched_total = int(stats.get("waves_launched_total") or 0)
        self.upgrades_merged_total = int(stats.get("upgrades_merged_total") or 0)
        self.items_quarantined_total = int(stats.get("items_quarantined_total") or 0)
        self.consecutive_failed_waves = int(stats.get("consecutive_failed_waves") or 0)
        self.consecutive_failed_runs = int(stats.get("consecutive_failed_runs") or 0)
        self.circuit_breaker_tripped = bool(stats.get("circuit_breaker_tripped", False))
        self.circuit_breaker_reason = str(stats.get("circuit_breaker_reason") or "")
        self.last_summit_at = stats.get("last_summit_at")
        self.last_summit_summary = str(stats.get("last_summit_summary") or "")
        self.last_wave_at = stats.get("last_wave_at")
        self.last_wave_summary = str(stats.get("last_wave_summary") or "")

        if isinstance(raw.get("directives"), list):
            self.directives = [dict(d) for d in raw["directives"] if isinstance(d, Mapping)][:20]
        if isinstance(raw.get("pr_reviews"), list):
            self.pr_reviews = [dict(r) for r in raw["pr_reviews"] if isinstance(r, Mapping)][:40]
        if isinstance(raw.get("chamber_messages"), list):
            self.chamber_messages = [dict(m) for m in raw["chamber_messages"] if isinstance(m, Mapping)][-80:]
        if isinstance(raw.get("last_codebase_health"), Mapping):
            self._health_cache = dict(raw["last_codebase_health"])
        if isinstance(raw.get("last_evolution_fitness"), Mapping):
            self._fitness_cache = dict(raw["last_evolution_fitness"])

    def _persist_state(self) -> None:
        payload = {
            "entity_id": ATHENA_ENTITY_ID,
            "name": "Athena",
            "title": "Prime Minister of Celestia",
            "sliding_pool_migrated": True,
            "evergreen_buffer_migrated": True,
            "synaptogenesis_genome_migrated": True,
            "noosphere_genome_migrated": True,
            "balanced_express_bundling_migrated": True,
            "balanced_express_3slot_v2_migrated": True,
            "config": self.config.to_dict(),
            "stats": {
                "horizon_theme_cursor": self.horizon_theme_cursor,
                "consecutive_empty_summits": self.consecutive_empty_summits,
                "summits_convened_total": self.summits_convened_total,
                "blueprints_approved_total": self.blueprints_approved_total,
                "waves_launched_total": self.waves_launched_total,
                "upgrades_merged_total": self.upgrades_merged_total,
                "items_quarantined_total": self.items_quarantined_total,
                "consecutive_failed_waves": self.consecutive_failed_waves,
                "consecutive_failed_runs": self.consecutive_failed_runs,
                "circuit_breaker_tripped": self.circuit_breaker_tripped,
                "circuit_breaker_reason": self.circuit_breaker_reason,
                "last_summit_at": self.last_summit_at,
                "last_summit_summary": self.last_summit_summary,
                "last_wave_at": self.last_wave_at,
                "last_wave_summary": self.last_wave_summary,
            },
            "directives": self.directives[:20],
            "pr_reviews": self.pr_reviews[:40],
            "chamber_messages": self.chamber_messages[-80:],
            "last_codebase_health": self._health_cache,
            "last_evolution_fitness": self._fitness_cache,
            "updated_at": _now_iso(self._now_utc()),
        }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting athena_chancellery.json", exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self.bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="athena_chancellery", priority=priority)
        try:
            self.bus.emit_nowait(ev)
        except Exception:
            pass

    def _signal_wake(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                if asyncio.get_running_loop() is loop:
                    self._wake_event.set()
                    return
            except RuntimeError:
                pass
            try:
                loop.call_soon_threadsafe(self._wake_event.set)
                return
            except RuntimeError:
                pass
        try:
            self._wake_event.set()
        except Exception:
            pass

    def _spawn_bg(self, coro: Any, *, name: str) -> bool:
        try:
            task = asyncio.get_running_loop().create_task(coro, name=name)
        except RuntimeError:
            coro.close()
            return False
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return True

    # Constitutional separation of powers: NO Shade moonlights as Grand Architect anymore!
    def is_architect_exempt(self, _shade_id: str) -> bool:
        return False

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

    def get_codebase_health(self, *, force_refresh: bool = False, allow_sync_scan: bool = True) -> dict[str, Any]:
        now_m = time.monotonic()
        if not force_refresh and self._health_cache is not None:
            # Refresh lazily in the background when stale (>10 min) so HTTP status/config calls never block
            if (now_m - self._health_cache_ts) >= 600.0 and not self._health_refreshing:
                self._schedule_bg_health_refresh()
            return dict(self._health_cache)
        if not force_refresh and not allow_sync_scan:
            if not self._health_refreshing:
                self._schedule_bg_health_refresh()
            return {
                "health_score": 100,
                "total_prod_files": 0,
                "total_prod_loc": 0,
                "monolith_count": 0,
                "critical_monolith_count": 0,
                "island_count": 0,
                "monoliths": [],
                "island_candidates": [],
                "shortcut_collisions": [],
                "route_collisions": [],
            }
        rep = scan_codebase_health(self.repo_root)
        syn = scan_organ_synaptogenesis(self.repo_root)
        fit = evaluate_red_queen_gauntlet(self.repo_root, synaptogenesis_report=syn)
        self._health_cache = rep
        self._fitness_cache = {
            "gauntlet_score": fit["gauntlet_score"],
            "avg_organ_degree": fit.get("avg_organ_degree", 0.0),
            "synapse_density_pct": fit["synapse_density_pct"],
            "darwin_bench_score": fit.get("darwin_bench_score"),
            "darwin_passed": fit.get("darwin_passed", 0),
            "darwin_total": fit.get("darwin_total", 0),
            "darwin_l2_score": fit.get("darwin_l2_score"),
            "darwin_l2_passed": fit.get("darwin_l2_passed", 0),
            "darwin_l2_total": fit.get("darwin_l2_total", 0),
            "darwin_l3_score": fit.get("darwin_l3_score"),
            "darwin_l3_passed": fit.get("darwin_l3_passed", 0),
            "darwin_l3_total": fit.get("darwin_l3_total", 0),
            "darwin_l4_score": fit.get("darwin_l4_score"),
            "darwin_l4_passed": fit.get("darwin_l4_passed", 0),
            "darwin_l4_total": fit.get("darwin_l4_total", 0),
            "active_frontier_level": fit.get("active_frontier_level", 1),
            **{f"darwin_l{n}_{suf}": fit.get(f"darwin_l{n}_{suf}", None if suf == "score" else 0) for n in (5, 6, 7, 8) for suf in ("score", "passed", "total")},
            "unlocked_tier": fit["unlocked_tier"],
            "passed_count": fit.get("passed_count", 0),
            "total_probes": fit.get("total_probes", 0),
            "active_synapses_count": fit["active_synapses_count"],
            "total_organs": fit["total_organs"],
        }
        self._health_cache_ts = now_m
        self._persist_state()
        return dict(rep)

    def _schedule_bg_health_refresh(self) -> None:
        if self._health_refreshing:
            return
        self._health_refreshing = True

        async def _bg_scan() -> None:
            try:
                rep = await asyncio.to_thread(scan_codebase_health, self.repo_root)
                syn = await asyncio.to_thread(scan_organ_synaptogenesis, self.repo_root)
                fit = await asyncio.to_thread(evaluate_red_queen_gauntlet, self.repo_root, synaptogenesis_report=syn)
                self._health_cache = rep
                self._fitness_cache = {
                    "gauntlet_score": fit["gauntlet_score"],
                    "avg_organ_degree": fit.get("avg_organ_degree", 0.0),
                    "synapse_density_pct": fit["synapse_density_pct"],
                    "darwin_bench_score": fit.get("darwin_bench_score"),
                    "darwin_passed": fit.get("darwin_passed", 0),
                    "darwin_total": fit.get("darwin_total", 0),
                    "darwin_l2_score": fit.get("darwin_l2_score"),
                    "darwin_l2_passed": fit.get("darwin_l2_passed", 0),
                    "darwin_l2_total": fit.get("darwin_l2_total", 0),
                    "darwin_l3_score": fit.get("darwin_l3_score"),
                    "darwin_l3_passed": fit.get("darwin_l3_passed", 0),
                    "darwin_l3_total": fit.get("darwin_l3_total", 0),
                    "unlocked_tier": fit["unlocked_tier"],
                    "passed_count": fit.get("passed_count", 0),
                    "total_probes": fit.get("total_probes", 0),
                    "active_synapses_count": fit["active_synapses_count"],
                    "total_organs": fit["total_organs"],
                }
                self._health_cache_ts = time.monotonic()
                self._persist_state()
            except Exception:
                logger.debug("Background Athena codebase health scan failed", exc_info=True)
            finally:
                self._health_refreshing = False

        if not self._spawn_bg(_bg_scan(), name="athena.bg_health_scan"):
            self._health_refreshing = False

    def record_pr_review(self, verdict: PRReviewVerdict) -> None:
        rec = verdict.to_dict()
        self.pr_reviews.insert(0, rec)
        self.pr_reviews = self.pr_reviews[:40]
        self._persist_state()
        self._emit("athena.pr_review.completed", rec, priority=Priority.NORMAL)

    def add_directive(self, text: str, *, source: str = "user") -> dict[str, Any]:
        clean = sanitize_rsi_text(text, max_len=280, single_line=True)
        if not clean:
            raise ValueError("Directive text must not be empty.")
        entry = {
            "id": f"dir_{uuid.uuid4().hex[:8]}",
            "text": clean,
            "source": str(source or "user"),
            "created_at": _now_iso(self._now_utc()),
        }
        self.directives.insert(0, entry)
        self.directives = self.directives[:20]
        self.consecutive_empty_summits = 0
        self._persist_state()
        self._emit("athena.directive.updated", {"directives": self.directives})
        return entry

    def delete_directive(self, directive_id: str) -> bool:
        before = len(self.directives)
        self.directives = [d for d in self.directives if str(d.get("id")) != str(directive_id)]
        if len(self.directives) == before:
            return False
        self._persist_state()
        self._emit("athena.directive.updated", {"directives": self.directives})
        return True

    def get_chamber_conversation(self) -> list[dict[str, Any]]:
        return [dict(m) for m in self.chamber_messages]

    def clear_chamber_conversation(self) -> None:
        self.chamber_messages = []
        self._persist_state()

    async def converse_in_chamber(
        self,
        task: str,
        *,
        brain: Any = None,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
        cancel_event: asyncio.Event | None = None,
        record_chamber: bool = True,
    ) -> dict[str, Any]:
        """Direct sovereign Chamber Chat with Athena (independent of HeavenlyPrinciples)."""
        clean_task = sanitize_rsi_text(task, max_len=2400)
        if not clean_task:
            raise ValueError("Message cannot be empty.")

        eff_brain = brain or self.brain
        status_snap = await asyncio.to_thread(self.get_status)
        health = status_snap.get("codebase_health") or {}
        live_context = {
            "chancellery_enabled": status_snap["enabled"],
            "active_directives": [d.get("text") for d in self.directives[:6]],
            "queue_counts": {
                "open": status_snap["open_count"],
                "in_progress": status_snap["in_progress_count"],
                "blocked": status_snap["blocked_count"],
                "tracks": status_snap["track_counts"],
            },
            "top_monoliths": (health.get("monoliths") or [])[:5],
            "island_count": health.get("island_count", 0),
            "shortcut_collisions": health.get("shortcut_collisions") or [],
            "latest_summit": status_snap.get("latest_summit_summary"),
            "recent_pr_reviews": [
                {"run_id": r.get("run_id"), "title": r.get("title"), "decision": r.get("decision"), "score": r.get("overall_score")}
                for r in self.pr_reviews[:4]
            ],
            "queued_blueprints": [
                {"id": it.get("id"), "track": it.get("track"), "priority": it.get("priority"), "title": it.get("title")}
                for it in (status_snap.get("pile_items") or [])[:8]
            ],
        }

        sys_prompt = f"{_ATHENA_CHAMBER_SYSTEM_PROMPT}\n\nLIVE CHANCELLERY STATE:\n{json.dumps(live_context, ensure_ascii=True)}"
        history_msgs = [
            {"role": m["role"], "content": str(m.get("content") or "")[:800]}
            for m in self.chamber_messages[-10:]
            if m.get("role") in ("user", "assistant")
        ]
        messages = [{"role": "system", "content": sys_prompt}, *history_msgs, {"role": "user", "content": clean_task}]

        raw_reply = ""
        model_used = "athena-sovereign"
        if eff_brain is not None:
            stream_fn = getattr(eff_brain, "stream_chat_completion", None) or getattr(eff_brain, "call_llm_stream", None)
            if callable(stream_fn):
                try:
                    res = await stream_fn(
                        messages,
                        on_text_delta=on_text_delta,
                        on_reasoning_delta=on_reasoning_delta,
                        cancel_event=cancel_event,
                    )
                    if isinstance(res, Mapping):
                        raw_reply = str(res.get("text") or res.get("content") or res.get("reply") or "")
                        model_used = str(res.get("model") or model_used)
                    elif isinstance(res, str):
                        raw_reply = res
                except Exception as exc:
                    logger.debug("Athena stream_fn fallback: %s", exc)
            if not raw_reply:
                call_fn = getattr(eff_brain, "call_chat_text", None) or getattr(eff_brain, "generate_text", None)
                if callable(call_fn):
                    try:
                        res = await call_fn(messages)
                        raw_reply = str(res.get("text") or res.get("reply") or "") if isinstance(res, Mapping) else str(res or "")
                        if on_text_delta and raw_reply:
                            on_text_delta(raw_reply)
                    except Exception as exc:
                        logger.debug("Athena text call fallback: %s", exc)
            if not raw_reply:
                json_caller = getattr(eff_brain, "call_structured_json", None) or getattr(eff_brain, "call_deepseek_json", None)
                if callable(json_caller):
                    try:
                        jres = await json_caller(
                            [
                                {
                                    "role": "system",
                                    "content": sys_prompt + '\nReturn JSON: {"reply": "your full response"}',
                                },
                                *history_msgs,
                                {"role": "user", "content": clean_task},
                            ],
                            timeout_s=60.0,
                        )
                        if isinstance(jres, Mapping) and isinstance(jres.get("data"), Mapping):
                            raw_reply = str(jres["data"].get("reply") or "")
                            model_used = str(jres.get("model") or model_used)
                            if on_text_delta and raw_reply:
                                on_text_delta(raw_reply)
                    except Exception as exc:
                        logger.warning("Athena chamber fallback JSON call failed: %s", exc)

        if not raw_reply:
            raw_reply = (
                f"I stand watch over Celestia's engineering charter. "
                f"Codebase health is {health.get('health_score', 100)}/100 with {health.get('monolith_count', 0)} monolith(s) "
                f"and {status_snap['open_count']} queued blueprint(s). Issue your directive and I will align the Cabinet."
            )
            if on_text_delta:
                on_text_delta(raw_reply)

        # Execute any inline Athena executive action tags cleanly
        actions_taken: list[str] = []
        for m in _ACTION_DIRECTIVE_RE.finditer(raw_reply):
            try:
                d = self.add_directive(m.group(1), source="chamber_chat")
                actions_taken.append(f"Directive recorded: {d['text']}")
            except Exception:
                pass
        for m in _ACTION_PRIORITIZE_RE.finditer(raw_reply):
            await self.manage_item(int(m.group(1)), "prioritize")
            actions_taken.append(f"Prioritized blueprint #{m.group(1)}")
        for m in _ACTION_DISMISS_RE.finditer(raw_reply):
            await self.manage_item(int(m.group(1)), "dismiss")
            actions_taken.append(f"Dismissed blueprint #{m.group(1)}")
        summit_m = _ACTION_SUMMIT_RE.search(raw_reply)
        if summit_m is not None:
            pitch_arg = str(summit_m.group(1) or "").strip()
            self._spawn_bg(
                self.convene_upgrade_summit(force=True, user_pitch=pitch_arg, trigger="chamber_chat"),
                name="athena.chamber_summit",
            )
            actions_taken.append("Convened Upgrade Cabinet Summit")

        clean_reply = _ANY_ATHENA_TAG_RE.sub("", raw_reply).strip()
        if actions_taken:
            clean_reply = f"{clean_reply}\n\n**Chancellery Action:** " + " · ".join(actions_taken)

        now_iso = _now_iso(self._now_utc())
        if record_chamber:
            self.chamber_messages.append(
                {
                    "id": f"u_{uuid.uuid4().hex[:8]}",
                    "role": "user",
                    "entity_id": ATHENA_ENTITY_ID,
                    "content": clean_task,
                    "ts": now_iso,
                }
            )
            self.chamber_messages.append(
                {
                    "id": f"a_{uuid.uuid4().hex[:8]}",
                    "role": "assistant",
                    "entity_id": ATHENA_ENTITY_ID,
                    "content": clean_reply,
                    "stance": "sovereign",
                    "mood_state": "sovereign_pride",
                    "model": model_used,
                    "ts": _now_iso(self._now_utc()),
                }
            )
            self.chamber_messages = self.chamber_messages[-80:]
            self._persist_state()

        return {
            "ok": True,
            "entity_id": ATHENA_ENTITY_ID,
            "name": "Athena",
            "title": "Prime Minister of Celestia",
            "stance": "sovereign",
            "mood_state": "sovereign_pride",
            "model": model_used,
            "reply": clean_reply,
            "actions_taken": actions_taken,
        }

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self._wake_event.clear()
        if self.memory is not None and hasattr(self.memory, "recover_orphaned_in_progress_backlog"):
            active_ids = (
                self.orchestrator.active_run_ids()
                if (self.orchestrator is not None and callable(getattr(self.orchestrator, "active_run_ids", None)))
                else ()
            )
            await asyncio.to_thread(
                self.memory.recover_orphaned_in_progress_backlog,
                active_ids,
                now=self._now_utc(),
            )
        if self.bus is not None:
            self._unsubscribers = [
                self.bus.subscribe("rsi.run.finished", self._on_run_finished, priority=Priority.NORMAL, name="athena.run_finished"),
                self.bus.subscribe("rsi.campaign.finished", self._on_campaign_finished, priority=Priority.NORMAL, name="athena.campaign_finished"),
                self.bus.subscribe("rsi.backlog.updated", self._on_backlog_updated, priority=Priority.LOW, name="athena.backlog_updated"),
            ]
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self._supervisory_loop(), name="athena_chancellery.loop")
        if self.is_auto_drain_active() or (self.config.enabled and self.config.auto_summit):
            self._spawn_bg(self._post_boot_resume(), name="athena_chancellery.boot_resume")
        self._schedule_bg_health_refresh()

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
        if not self._stop_event.is_set():
            await self.tick_chancellery()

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
                await self.tick_chancellery()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("AthenaChancelleryDaemon supervisory tick failed", exc_info=True)

    async def tick_chancellery(self) -> dict[str, Any]:
        if not self.config.enabled or not self._is_system_healthy():
            return {"ok": True, "skipped": True, "reason": "disabled_or_unhealthy"}
        out: dict[str, Any] = {"ok": True}
        if not self._summit_busy:
            try:
                await asyncio.to_thread(self.summit_runner.revalidate_pile_against_head, now_utc=self._now_utc())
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
        ready_open = len(open_items)
        now_m = time.monotonic()
        eff_interval = (
            self.config.summit_check_interval_s
            if self.consecutive_empty_summits == 0
            else min(300.0, 30.0 * (2 ** min(3, self.consecutive_empty_summits)))
        )
        urgent_empty = ready_open == 0 and (
            self._last_summit_mono == 0.0
            or (now_m - self._last_summit_mono) >= (15.0 if self.consecutive_empty_summits == 0 else eff_interval)
        )
        below_low = ready_open < self.config.low_watermark and (
            self._last_summit_mono == 0.0 or (now_m - self._last_summit_mono) >= eff_interval
        )
        below_high_periodic = (
            ready_open >= self.config.low_watermark
            and ready_open < self.config.high_watermark
            and (now_m - self._last_summit_mono) >= max(eff_interval, self.config.summit_check_interval_s * 4.0)
        )
        need_summit = (
            self.config.auto_summit
            and not self._summit_busy
            and (urgent_empty or below_low or below_high_periodic)
        )
        if need_summit:
            out["summit_spawned"] = True
            self._spawn_bg(self.convene_upgrade_summit(force=False, trigger="auto_watermark"), name="athena.auto_summit")

        if self.is_auto_drain_active() and len(open_items) > 0 and not self._drainer_busy:
            out["drain"] = await self.drain_next_wave(force=False)
        return out

    async def convene_upgrade_summit(
        self,
        *,
        force: bool = False,
        user_pitch: str = "",
        trigger: str = "manual",
    ) -> dict[str, Any]:
        if not force and not (self.config.enabled and self.config.auto_summit):
            return {"ok": True, "skipped": True, "reason": "summit_disabled"}
        if not force and not self._is_system_healthy():
            return {"ok": True, "skipped": True, "reason": "system_unhealthy"}
        if self._summit_lock.locked():
            return {"ok": True, "skipped": True, "reason": "summit_in_progress"}

        if force:
            self.consecutive_empty_summits = 0
        async with self._summit_lock:
            self._summit_busy = True
            self._last_summit_mono = time.monotonic()
            self._emit("athena.summit.started", {"trigger": trigger, "user_pitch": user_pitch[:160]})
            try:
                res = await self.summit_runner.convene_summit(
                    high_watermark=self.config.high_watermark,
                    max_new_per_summit=6,
                    track_weights=self.config.track_weights,
                    directives=self.directives,
                    recent_pr_reviews=self.pr_reviews,
                    user_pitch=user_pitch,
                    trigger=trigger,
                    theme_cursor=self.horizon_theme_cursor,
                    now_utc=self._now_utc(),
                )
                if "next_theme_cursor" in res:
                    self.horizon_theme_cursor = int(res["next_theme_cursor"])
                else:
                    self.horizon_theme_cursor += 1
                stocked = int(res.get("stocked") or 0)
                if stocked > 0:
                    self.consecutive_empty_summits = 0
                elif not res.get("skipped"):
                    self.consecutive_empty_summits += 1
                if res.get("summit"):
                    self.summits_convened_total += 1
                    self.last_summit_at = _now_iso(self._now_utc())
                    summ = res["summit"]
                    synth_cnt = int(summ.get("evergreen_synthesized_count") or 0)
                    synth_note = f" ({synth_cnt} evergreen)" if synth_cnt > 0 else ""
                    self.last_summit_summary = (
                        f"Cabinet Summit: {summ.get('approved_count', stocked)} approved{synth_note}, "
                        f"{summ.get('deferred_count', 0)} deferred, {summ.get('rejected_count', 0)} rejected."
                    )
                elif res.get("skipped"):
                    self.last_summit_summary = f"Queue already at watermark ({res.get('open_count', 0)}/{self.config.high_watermark})."
                elif res.get("error"):
                    self.last_summit_summary = f"Summit error: {str(res.get('error'))[:160]}"

                if stocked > 0:
                    self.blueprints_approved_total += stocked
                    if self.memory is not None and hasattr(self.memory, "render_rsi_backlog_markdown"):
                        try:
                            await asyncio.to_thread(
                                self.memory.render_rsi_backlog_markdown,
                                self.repo_root / "data" / "rsi_backlog.md",
                            )
                        except Exception:
                            pass
                self._persist_state()
                self._emit("athena.summit.completed", {**res, "summary": self.last_summit_summary})
                if stocked > 0 and self.is_auto_drain_active():
                    self._signal_wake()
                    self._spawn_bg(self.drain_next_wave(force=False), name="athena.post_summit_fill")
                return res
            finally:
                self._summit_busy = False

    # Backwards-compatible alias for legacy conveyor callers / tools
    async def run_architect_refill(self, *, force: bool = False) -> dict[str, Any]:
        return await self.convene_upgrade_summit(force=force, trigger="refill_alias")

    def _reconcile_active_slots(self) -> None:
        if self.orchestrator is None or not callable(getattr(self.orchestrator, "active_run_ids", None)):
            return
        try:
            live_ids = {int(rid) for rid in (self.orchestrator.active_run_ids() or ())}
        except Exception:
            return
        for rid in list(self._active_slot_runs.keys()):
            if rid not in live_ids:
                self._active_slot_runs.pop(rid, None)

    def _schedule_sliding_topup(self) -> None:
        if self._topup_scheduled or self._stop_event.is_set():
            return
        self._topup_scheduled = True

        async def _topup() -> None:
            try:
                delay = max(0.0, float(self.config.post_run_topup_delay_s))
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                        return
                    except TimeoutError:
                        pass
                if not self._stop_event.is_set():
                    await self.tick_chancellery()
            finally:
                self._topup_scheduled = False

        if not self._spawn_bg(_topup(), name="athena.sliding_topup"):
            self._topup_scheduled = False

    def select_next_2wide_wave(
        self,
        open_items: Sequence[Mapping[str, Any]],
        *,
        max_items: int | None = None,
        claimed_files: set[str] | None = None,
        active_fe_count: int = 0,
        blocked_titles: set[str] | None = None,
        blocked_run_ids: set[int] | None = None,
        active_epic_ids: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[RSIProposal]]:
        """Pick up to `max_items` file-disjoint items respecting frontend cap, ready_to_merge dedup, and Epic ordering."""
        cap = max(1, min(5, int(max_items if max_items is not None else self.config.max_parallel_per_wave)))
        max_fe = max(1, min(cap, int(self.config.max_frontend_per_wave)))
        sorted_items = sorted(
            [dict(it) for it in open_items if isinstance(it, Mapping) and str(it.get("status") or "open") == "open"],
            key=lambda x: (-int(x.get("priority") or 0), int(x.get("id") or 0)),
        )
        selected_items: list[dict[str, Any]] = []
        selected_props: list[RSIProposal] = []
        eff_claimed: set[str] = set(claimed_files or ())
        eff_blocked_titles = {str(t).strip().lower() for t in (blocked_titles or ()) if str(t).strip()}
        eff_blocked_rids = {int(r) for r in (blocked_run_ids or ())}
        eff_epics = {str(e).strip() for e in (active_epic_ids or ()) if str(e).strip()}
        fe_count = max(0, int(active_fe_count))

        for it in sorted_items:
            raw_rid = it.get("linked_run_id")
            if raw_rid is not None and int(raw_rid) in eff_blocked_rids:
                continue
            ttl_low = str(it.get("title") or "").strip().lower()
            if ttl_low and ttl_low in eff_blocked_titles:
                continue
            ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
            bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
            epic_id = str(ev.get("epic_id") or bp.get("epic_id") or "").strip()
            if epic_id and epic_id in eff_epics:
                continue
            prop = _proposal_from_backlog_item(it)
            scope = _normalize_scope_set(prop.files_in_scope if prop is not None else (it.get("suggested_files") or ()))
            if scope and (scope & eff_claimed):
                continue
            touches_fe = any(f.startswith("web/src/") for f in scope)
            if touches_fe and fe_count >= max_fe:
                continue
            selected_items.append(it)
            if prop is not None:
                selected_props.append(prop)
            eff_claimed.update(scope)
            if epic_id:
                eff_epics.add(epic_id)
            if touches_fe:
                fe_count += 1
            if len(selected_items) >= cap:
                break

        return selected_items, selected_props

    async def drain_next_wave(self, *, force: bool = False) -> dict[str, Any]:
        if self.orchestrator is None or self.memory is None:
            return {"ok": False, "skipped": True, "reason": "orchestrator_or_memory_unavailable"}
        if not force and not self.is_auto_drain_active():
            return {"ok": True, "skipped": True, "reason": "auto_drain_paused_or_breaker_tripped"}
        if not force and not self._is_system_healthy():
            return {"ok": True, "skipped": True, "reason": "system_unhealthy"}
        if self.project_orchestrator is not None and self.project_orchestrator.is_busy():
            return {"ok": True, "skipped": True, "reason": "project_orchestrator_busy"}
        if self._drain_lock.locked():
            return {"ok": True, "skipped": True, "reason": "drainer_busy"}

        async with self._drain_lock:
            self._drainer_busy = True
            try:
                self._reconcile_active_slots()
                mq = getattr(self.orchestrator, "merge_queue", None)
                if not force and mq is not None:
                    pending_rst = bool(getattr(mq, "_pending_restart", False))
                    merged_batch = getattr(mq, "_merged_in_batch", ())
                    merged_credit = int(getattr(mq, "_merged_credits_in_batch", 0) or len(merged_batch))
                    if pending_rst and merged_credit >= int(self.config.max_merges_before_hotswap):
                        return {
                            "ok": True,
                            "skipped": True,
                            "reason": "draining_for_hotswap",
                            "merged_pending_restart": merged_credit,
                        }

                orch_cap = max(
                    1,
                    int(
                        getattr(
                            getattr(self.orchestrator, "config", None),
                            "max_concurrent_runs",
                            self.config.max_parallel_per_wave,
                        )
                    ),
                )
                slot_cap = min(int(self.config.max_parallel_per_wave), orch_cap)
                if callable(getattr(self.orchestrator, "active_run_count", None)):
                    active_count = int(self.orchestrator.active_run_count())
                else:
                    active_count = len(self._active_slot_runs)
                free_slots = slot_cap - active_count
                if free_slots <= 0:
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "all_slots_busy",
                        "active_slots": active_count,
                        "max_slots": slot_cap,
                    }

                active_claimed_files: set[str] = set()
                active_fe_rids: set[int] = set()
                active_epic_ids: set[str] = set()
                for rid, info in self._active_slot_runs.items():
                    fset = info.get("files") or set()
                    active_claimed_files.update(fset)
                    if info.get("epic_id"):
                        active_epic_ids.add(str(info["epic_id"]))
                    if bool(info.get("touches_fe")) or any(str(f).startswith("web/src/") for f in fset):
                        active_fe_rids.add(int(rid))
                if callable(getattr(self.orchestrator, "active_run_scopes", None)):
                    for sc in (self.orchestrator.active_run_scopes() or ()):
                        if not isinstance(sc, Mapping):
                            continue
                        sc_files = _normalize_scope_set(sc.get("files_in_scope") or ())
                        active_claimed_files.update(sc_files)
                        if any(f.startswith("web/src/") for f in sc_files):
                            raw_rid = sc.get("run_id")
                            active_fe_rids.add(int(raw_rid) if raw_rid is not None else -len(active_fe_rids) - 1)
                active_fe_count = len(active_fe_rids)

                open_items = await asyncio.to_thread(self.memory.list_rsi_backlog, status="open", limit=40)
                if not open_items:
                    return {"ok": True, "skipped": True, "reason": "pile_empty"}

                blocked_titles: set[str] = set()
                blocked_rids: set[int] = set()
                if hasattr(self.memory, "list_rsi_runs"):
                    def _load_blocked_runs() -> tuple[set[str], set[int]]:
                        bt: set[str] = set()
                        br: set[int] = set()
                        for st_name in ("ready_to_merge", "merged"):
                            for rr in (self.memory.list_rsi_runs(status=st_name, limit=25) or ()):
                                if rr.get("id") is not None:
                                    br.add(int(rr["id"]))
                                if rr.get("title"):
                                    bt.add(str(rr["title"]).strip().lower())
                        return bt, br
                    blocked_titles, blocked_rids = await asyncio.to_thread(_load_blocked_runs)

                now_utc = self._now_utc()
                use_sliding_bg = callable(getattr(self.orchestrator, "start_background_run", None))
                if use_sliding_bg:
                    wave_bundles = await asyncio.to_thread(
                        coalesce_wave_bundles,
                        self.repo_root,
                        open_items,
                        max_slots=free_slots,
                        max_items_per_bundle=(
                            int(self.config.max_items_per_bundle) if self.config.enable_bundling else 1
                        ),
                        max_fe=int(self.config.max_frontend_per_wave),
                        claimed_files=active_claimed_files,
                        active_fe_count=active_fe_count,
                        blocked_titles=blocked_titles,
                        blocked_run_ids=blocked_rids,
                        active_epic_ids=active_epic_ids,
                        enable_bundling=bool(self.config.enable_bundling),
                        memory=self.memory,
                        now_utc=now_utc,
                    )
                    if not wave_bundles:
                        return {
                            "ok": True,
                            "skipped": True,
                            "reason": "no_disjoint_items",
                            "active_slots": active_count,
                            "max_slots": slot_cap,
                        }

                    launched_run_ids: list[int] = []
                    launched_bids: list[int] = []
                    bundle_summaries: list[str] = []
                    last_err = ""
                    supports_bids_kw = False
                    try:
                        sb_sig = inspect.signature(self.orchestrator.start_background_run)
                        supports_bids_kw = (
                            "backlog_ids" in sb_sig.parameters
                            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sb_sig.parameters.values())
                        )
                    except (TypeError, ValueError):
                        supports_bids_kw = False

                    for b_spec in wave_bundles:
                        b_ids = [int(x) for x in (b_spec.get("backlog_ids") or ()) if int(x) > 0]
                        if not b_ids:
                            continue
                        lead_bid = b_ids[0]
                        prop = b_spec["proposal"]
                        scope = set(b_spec.get("files_in_scope") or ())
                        for bid in b_ids:
                            await asyncio.to_thread(
                                self.memory.update_rsi_backlog_item,
                                bid,
                                status="in_progress",
                                now=now_utc,
                            )
                        start_kwargs: dict[str, Any] = {
                            "trigger_source": "self_diagnosis",
                            "user_goal": prop.problem_statement,
                            "precomputed_proposal": prop,
                            "backlog_id": lead_bid,
                            "thread_id": "athena_chancellery",
                        }
                        if supports_bids_kw:
                            start_kwargs["backlog_ids"] = b_ids
                        start_res = await self.orchestrator.start_background_run(**start_kwargs)
                        if start_res.get("ok") and start_res.get("run_id"):
                            rid = int(start_res["run_id"])
                            self._active_slot_runs[rid] = {
                                "backlog_id": lead_bid,
                                "backlog_ids": list(b_ids),
                                "bundle_size": int(b_spec.get("bundle_size") or len(b_ids)),
                                "bundle_kind": str(b_spec.get("bundle_kind") or "single"),
                                "epic_id": str(b_spec.get("epic_id") or ""),
                                "files": set(scope),
                                "touches_fe": bool(b_spec.get("touches_fe")),
                                "title": prop.title,
                            }
                            for bid in b_ids:
                                await asyncio.to_thread(
                                    self.memory.update_rsi_backlog_item,
                                    bid,
                                    status="in_progress",
                                    linked_run_id=rid,
                                    now=now_utc,
                                )
                            launched_run_ids.append(rid)
                            launched_bids.extend(b_ids)
                            bundle_summaries.append(
                                f"[{'+'.join(f'#{b}' for b in b_ids)}]" if len(b_ids) > 1 else f"#{lead_bid}"
                            )
                        else:
                            last_err = str(start_res.get("error") or "start_background_run rejected")
                            for bid in b_ids:
                                await asyncio.to_thread(
                                    self.memory.update_rsi_backlog_item,
                                    bid,
                                    status="open",
                                    linked_run_id=None,
                                    now=self._now_utc(),
                                )

                    if not launched_bids:
                        return {"ok": False, "error": last_err or "Failed to launch any slot"}

                    new_active = active_count + len(launched_run_ids)
                    self.waves_launched_total += 1
                    self.last_wave_at = _now_iso(now_utc)
                    self.last_wave_summary = (
                        f"Sliding pool ({new_active}/{slot_cap} active): launched "
                        + ", ".join(bundle_summaries)
                    )
                    self._persist_state()
                    self._emit(
                        "athena.wave.started",
                        {
                            "launched_run_ids": launched_run_ids,
                            "backlog_ids": launched_bids,
                            "active_slots": new_active,
                            "max_slots": slot_cap,
                            "summary": self.last_wave_summary,
                        },
                        priority=Priority.HIGH,
                    )
                    return {
                        "ok": True,
                        "launched_run_ids": launched_run_ids,
                        "backlog_ids": launched_bids,
                        "active_slots": new_active,
                        "max_slots": slot_cap,
                    }

                wave_items, wave_props = self.select_next_2wide_wave(
                    open_items,
                    max_items=free_slots,
                    claimed_files=active_claimed_files,
                    active_fe_count=active_fe_count,
                    blocked_titles=blocked_titles,
                    blocked_run_ids=blocked_rids,
                    active_epic_ids=active_epic_ids,
                )
                if not wave_items:
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": "no_disjoint_items",
                        "active_slots": active_count,
                        "max_slots": slot_cap,
                    }

                # Legacy fallback when a mock orchestrator only implements start_campaign()
                if self.orchestrator.is_busy():
                    return {"ok": True, "skipped": True, "reason": "orchestrator_busy"}
                wave_ids = [int(it["id"]) for it in wave_items]
                for bid in wave_ids:
                    await asyncio.to_thread(self.memory.update_rsi_backlog_item, bid, status="in_progress", now=now_utc)

                goal_summary = f"Athena Chancellery {len(wave_items)}-Slot Wave: " + "; ".join(
                    f"#{it['id']} {str(it.get('title') or '')[:70]}" for it in wave_items
                )
                start_res = await self.orchestrator.start_campaign(
                    goal=goal_summary,
                    max_items=len(wave_items),
                    trigger_source="self_diagnosis",
                    backlog_items=wave_items,
                    precomputed_proposals=wave_props if len(wave_props) == len(wave_items) else (),
                    thread_id="athena_chancellery",
                )
                if not start_res.get("ok"):
                    for bid in wave_ids:
                        await asyncio.to_thread(self.memory.update_rsi_backlog_item, bid, status="open", now=self._now_utc())
                    return {"ok": False, "error": start_res.get("error") or "start_campaign rejected"}

                cid = int(start_res.get("campaign_id") or 0) or None
                self._active_wave_campaign_id = cid
                self._active_wave_backlog_ids = list(wave_ids)
                self._active_wave_merged_ids = set()
                self._active_wave_failed_ids = set()
                self.waves_launched_total += 1
                self.last_wave_at = _now_iso(now_utc)
                self.last_wave_summary = (
                    f"Wave #{self.waves_launched_total} (campaign #{cid}): executing {len(wave_items)} reviewed item(s) "
                    + ", ".join(f"#{b}" for b in wave_ids)
                )
                self._persist_state()
                self._emit(
                    "athena.wave.started",
                    {"campaign_id": cid, "backlog_ids": wave_ids, "summary": self.last_wave_summary},
                    priority=Priority.HIGH,
                )
                return {"ok": True, "campaign_id": cid, "backlog_ids": wave_ids}
            finally:
                self._drainer_busy = False

    async def _record_item_failure_strike(
        self,
        backlog_id: int,
        error_msg: str,
        *,
        unbundle_next: bool = False,
    ) -> dict[str, Any] | None:
        if self.memory is None or not hasattr(self.memory, "get_rsi_backlog_item"):
            return None
        item = await asyncio.to_thread(self.memory.get_rsi_backlog_item, backlog_id)
        if item is None:
            return None
        ev = dict(item.get("evidence") or {}) if isinstance(item.get("evidence"), Mapping) else {}
        if unbundle_next:
            ev["unbundle_next"] = True
        err_low = str(error_msg or "").lower()
        if "cancellederror" in err_low or "cancelled during" in err_low or "cancelled by user" in err_low:
            ev["last_cancelled_at"] = _now_iso(self._now_utc())
            return await asyncio.to_thread(
                self.memory.update_rsi_backlog_item,
                backlog_id,
                status="open",
                linked_run_id=None,
                evidence=ev,
                now=self._now_utc(),
            )

        strikes = int(ev.get("strikes") or 0) + 1
        ev["strikes"] = strikes
        ev["last_error"] = sanitize_rsi_text(error_msg or "RSI build/review failed", max_len=400, single_line=True)
        ev["last_failed_at"] = _now_iso(self._now_utc())
        try:
            if (self.repo_root / ".git").exists():
                head_sha = await asyncio.to_thread(self.summit_runner._current_head_sha)
                if head_sha:
                    ev["last_failed_head_sha"] = head_sha
        except Exception:
            pass

        bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
        is_epic_or_darwin = bool(
            ev.get("epic_id")
            or bp.get("epic_id")
            or str(bp.get("slug") or "").startswith("darwin-")
        )
        eff_max_strikes = int(self.config.max_item_strikes) + (1 if is_epic_or_darwin else 0)
        quarantined = strikes >= eff_max_strikes
        new_status = "blocked" if quarantined else "open"
        if quarantined:
            new_prio = int(item.get("priority") or 7)
        elif is_epic_or_darwin:
            new_prio = max(9, int(item.get("priority") or 10) - 1)
        else:
            new_prio = max(1, int(item.get("priority") or 7) - 1)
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
        return upd

    async def _on_run_finished(self, event: Event) -> None:
        p = event.payload if isinstance(event.payload, Mapping) else {}
        status = str(p.get("status") or "").strip().lower()
        raw_rid = p.get("run_id")
        slot_info: dict[str, Any] | None = None
        if raw_rid is not None and not isinstance(raw_rid, bool):
            try:
                slot_info = self._active_slot_runs.pop(int(raw_rid), None)
            except (TypeError, ValueError):
                slot_info = None

        raw_bid = p.get("backlog_id")
        if (raw_bid is None or isinstance(raw_bid, bool)) and slot_info is not None:
            raw_bid = slot_info.get("backlog_id")
        bid: int | None = None
        if raw_bid is not None and not isinstance(raw_bid, bool):
            try:
                parsed = int(raw_bid)
                if parsed > 0:
                    bid = parsed
            except (TypeError, ValueError):
                bid = None

        raw_bids_list = p.get("backlog_ids")
        if not isinstance(raw_bids_list, (list, tuple)) and slot_info is not None:
            raw_bids_list = slot_info.get("backlog_ids")
        bids: list[int] = []
        if isinstance(raw_bids_list, (list, tuple)):
            for rb in raw_bids_list:
                if rb is not None and not isinstance(rb, bool):
                    try:
                        pv = int(rb)
                        if pv > 0 and pv not in bids:
                            bids.append(pv)
                    except (TypeError, ValueError):
                        pass
        if not bids and bid is not None:
            bids.append(bid)

        requeued_bids: list[int] = []
        if isinstance(p.get("requeued_backlog_ids"), (list, tuple)):
            for rb in p["requeued_backlog_ids"]:
                if rb is not None and not isinstance(rb, bool):
                    try:
                        pv = int(rb)
                        if pv > 0 and pv not in requeued_bids:
                            requeued_bids.append(pv)
                    except (TypeError, ValueError):
                        pass

        if status == "merged":
            credit = max(1, len(bids) or int(p.get("merge_credit") or 1))
            self.upgrades_merged_total += credit
            self.consecutive_failed_runs = 0
            self.consecutive_failed_waves = 0
            self.consecutive_empty_summits = 0
            self._health_cache = None  # invalidate codebase map after merge
            for m_bid in bids:
                if m_bid in self._active_wave_backlog_ids:
                    self._active_wave_merged_ids.add(m_bid)
                if self.memory is not None and hasattr(self.memory, "update_rsi_backlog_item"):
                    await asyncio.to_thread(
                        self.memory.update_rsi_backlog_item,
                        m_bid,
                        status="resolved",
                        linked_run_id=raw_rid,
                        now=self._now_utc(),
                    )
            try:
                await asyncio.to_thread(self.summit_runner.revalidate_pile_against_head, now_utc=self._now_utc())
            except Exception:
                pass
            for rq_bid in requeued_bids:
                if self.memory is not None and hasattr(self.memory, "update_rsi_backlog_item"):
                    await asyncio.to_thread(
                        self.memory.update_rsi_backlog_item,
                        rq_bid,
                        status="open",
                        linked_run_id=None,
                        now=self._now_utc(),
                    )
            merged_rid = raw_rid
            merged_title = str(p.get("summary") or "")

            async def _record_fitness() -> None:
                try:
                    syn = await asyncio.to_thread(scan_organ_synaptogenesis, self.repo_root)
                    fit = await asyncio.to_thread(evaluate_red_queen_gauntlet, self.repo_root, synaptogenesis_report=syn)
                    self._fitness_cache = {
                        "gauntlet_score": fit["gauntlet_score"],
                        "avg_organ_degree": fit.get("avg_organ_degree", 0.0),
                        "synapse_density_pct": fit["synapse_density_pct"],
                        "darwin_bench_score": fit.get("darwin_bench_score"),
                        "darwin_passed": fit.get("darwin_passed", 0),
                        "darwin_total": fit.get("darwin_total", 0),
                        "darwin_l2_score": fit.get("darwin_l2_score"),
                        "darwin_l2_passed": fit.get("darwin_l2_passed", 0),
                        "darwin_l2_total": fit.get("darwin_l2_total", 0),
                        "darwin_l3_score": fit.get("darwin_l3_score"),
                        "darwin_l3_passed": fit.get("darwin_l3_passed", 0),
                        "darwin_l3_total": fit.get("darwin_l3_total", 0),
                        "darwin_l4_score": fit.get("darwin_l4_score"),
                        "darwin_l4_passed": fit.get("darwin_l4_passed", 0),
                        "darwin_l4_total": fit.get("darwin_l4_total", 0),
                        "active_frontier_level": fit.get("active_frontier_level", 1),
                        **{f"darwin_l{n}_{suf}": fit.get(f"darwin_l{n}_{suf}", None if suf == "score" else 0) for n in (5, 6, 7, 8) for suf in ("score", "passed", "total")},
                        "unlocked_tier": fit["unlocked_tier"],
                        "passed_count": fit.get("passed_count", 0),
                        "total_probes": fit.get("total_probes", 0),
                        "active_synapses_count": fit["active_synapses_count"],
                        "total_organs": fit["total_organs"],
                    }
                    await asyncio.to_thread(
                        append_fitness_snapshot,
                        self._fitness_history_path,
                        {**self._fitness_cache, "merged_run_id": merged_rid, "title": merged_title},
                    )
                    self._persist_state()
                except Exception:
                    logger.debug("Failed recording Athena fitness snapshot", exc_info=True)

            self._spawn_bg(_record_fitness(), name="athena.record_fitness")
            self._persist_state()
        elif status in ("failed", "rejected"):
            err = str(p.get("error") or p.get("summary") or f"RSI run {status}")
            was_multi_bundle = len(bids) >= 2
            for f_bid in bids:
                if f_bid in requeued_bids:
                    continue
                if f_bid in self._active_wave_backlog_ids:
                    self._active_wave_failed_ids.add(f_bid)
                await self._record_item_failure_strike(f_bid, err, unbundle_next=was_multi_bundle)
            self.consecutive_failed_runs += 1
            self.consecutive_failed_waves = self.consecutive_failed_runs // max(
                2,
                min(4, int(self.config.max_parallel_per_wave)),
            )
            if self.consecutive_failed_runs >= int(self.config.max_consecutive_failed_waves) * 2:
                self.circuit_breaker_tripped = True
                self.circuit_breaker_reason = (
                    f"{self.consecutive_failed_runs} consecutive runs failed with 0 merges; Athena paused auto-drain."
                )
                self._emit(
                    "athena.circuit_breaker",
                    {"tripped": True, "reason": self.circuit_breaker_reason},
                    priority=Priority.HIGH,
                )
            self._persist_state()
        elif status == "cancelled":
            for c_bid in bids:
                if self.memory is not None and hasattr(self.memory, "update_rsi_backlog_item"):
                    await asyncio.to_thread(
                        self.memory.update_rsi_backlog_item,
                        c_bid,
                        status="open",
                        linked_run_id=None,
                        now=self._now_utc(),
                    )

        if self.config.enabled and not self.circuit_breaker_tripped:
            self._schedule_sliding_topup()

    async def _on_campaign_finished(self, event: Event) -> None:
        p = event.payload if isinstance(event.payload, Mapping) else {}
        cid = p.get("campaign_id")
        merged_runs = int(p.get("merged_runs") or 0)
        failed_runs = int(p.get("failed_runs") or 0)
        total_runs = int(p.get("total_runs") or 0)

        if self._active_wave_campaign_id is not None and cid == self._active_wave_campaign_id:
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
            self._health_cache = None
            await asyncio.to_thread(self.summit_runner.revalidate_pile_against_head, now_utc=self._now_utc())
        elif failed_runs > 0 and merged_runs == 0:
            self.consecutive_failed_waves += 1
            if self.consecutive_failed_waves >= self.config.max_consecutive_failed_waves:
                self.circuit_breaker_tripped = True
                self.circuit_breaker_reason = (
                    f"{self.consecutive_failed_waves} consecutive waves failed with 0 merges; Athena paused auto-drain."
                )
                self._emit("athena.circuit_breaker", {"tripped": True, "reason": self.circuit_breaker_reason}, priority=Priority.HIGH)

        self._persist_state()
        if self.config.enabled and not self.circuit_breaker_tripped:
            self._spawn_bg(self._post_wave_continue(), name="athena.post_wave")

    async def _post_wave_continue(self) -> None:
        delay = max(0.0, float(self.config.post_wave_settle_s))
        if delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                return
            except TimeoutError:
                pass
        if not self._stop_event.is_set():
            await self.tick_chancellery()

    async def _on_backlog_updated(self, _event: Event) -> None:
        if self.is_auto_drain_active():
            self._wake_event.set()

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        auto_summit: bool | None = None,
        auto_refill: bool | None = None,
        auto_drain: bool | None = None,
        low_watermark: int | None = None,
        high_watermark: int | None = None,
        max_parallel_per_wave: int | None = None,
        max_frontend_per_wave: int | None = None,
        max_merges_before_hotswap: int | None = None,
        enable_bundling: bool | None = None,
        max_items_per_bundle: int | None = None,
        min_review_score: float | None = None,
        reset_circuit_breaker: bool = False,
        **_ignored: Any,
    ) -> dict[str, Any]:
        if enabled is not None:
            self.config.enabled = bool(enabled)
        eff_summit = auto_summit if auto_summit is not None else auto_refill
        if eff_summit is not None:
            self.config.auto_summit = bool(eff_summit)
        if auto_drain is not None:
            self.config.auto_drain = bool(auto_drain)
        if low_watermark is not None:
            self.config.low_watermark = max(1, min(15, int(low_watermark)))
        if high_watermark is not None:
            self.config.high_watermark = max(self.config.low_watermark, min(20, int(high_watermark)))
        if max_parallel_per_wave is not None:
            self.config.max_parallel_per_wave = max(1, min(5, int(max_parallel_per_wave)))
        if max_frontend_per_wave is not None:
            self.config.max_frontend_per_wave = max(1, min(2, int(max_frontend_per_wave)))
        if max_merges_before_hotswap is not None:
            self.config.max_merges_before_hotswap = max(1, min(12, int(max_merges_before_hotswap)))
        if enable_bundling is not None:
            self.config.enable_bundling = bool(enable_bundling)
        if max_items_per_bundle is not None:
            self.config.max_items_per_bundle = max(1, min(4, int(max_items_per_bundle)))
        if min_review_score is not None:
            self.config.min_review_score = max(5.0, min(9.5, float(min_review_score)))
            self.pr_reviewer.config.min_overall_score = float(self.config.min_review_score)
        if reset_circuit_breaker:
            self.circuit_breaker_tripped = False
            self.circuit_breaker_reason = ""
            self.consecutive_failed_waves = 0
            self.consecutive_failed_runs = 0
        self._persist_state()
        if self.config.enabled and not self.circuit_breaker_tripped:
            self._signal_wake()
        st = self.get_status()
        self._emit("athena.status.updated", st)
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
            return {"ok": False, "error": f"Unknown action: {action!r}"}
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

        def _compact(it: Mapping[str, Any]) -> dict[str, Any]:
            ev = it.get("evidence") if isinstance(it.get("evidence"), Mapping) else {}
            bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
            files = list(it.get("suggested_files") or bp.get("files_in_scope") or [])[:5]
            tr = classify_engineering_track(
                title=str(it.get("title") or ""),
                problem_statement=str(it.get("problem_statement") or ""),
                proposed_architecture=str(bp.get("proposed_architecture") or ""),
                files_in_scope=files,
                explicit_track=str(ev.get("track") or bp.get("track") or ""),
            )
            return {
                "id": it.get("id"),
                "title": it.get("title"),
                "priority": int(it.get("priority") or 5),
                "status": str(it.get("status") or "open"),
                "source": str(it.get("source") or ""),
                "domain": _classify_blueprint_domain(files, str(it.get("title") or ""), str(ev.get("domain") or "")),
                "track": tr,
                "proposer_name": str(ev.get("proposer_name") or ""),
                "athena_score": ev.get("athena_score"),
                "files_in_scope": files,
                "has_blueprint": bool(bp),
                "strikes": int(ev.get("strikes") or 0),
                "max_strikes": int(self.config.max_item_strikes),
                "last_error": str(ev.get("last_error") or "")[:200],
                "linked_run_id": it.get("linked_run_id"),
                "updated_at": it.get("updated_at"),
            }

        pile_items = [_compact(i) for i in (*in_prog_items, *open_items, *blocked_items)]
        track_counts = {k: 0 for k in VALID_ENGINEERING_TRACKS}
        for item in pile_items:
            if item["status"] in ("open", "in_progress"):
                track_counts[item["track"]] = track_counts.get(item["track"], 0) + 1

        health = self.get_codebase_health(force_refresh=False, allow_sync_scan=False)
        recent_summits = self.summit_runner.list_summits(limit=5)
        avg_pr_score = (
            round(sum(float(r.get("overall_score") or 0.0) for r in self.pr_reviews[:10]) / len(self.pr_reviews[:10]), 2)
            if self.pr_reviews
            else None
        )
        self._reconcile_active_slots()
        active_slots = (
            int(self.orchestrator.active_run_count())
            if (self.orchestrator is not None and callable(getattr(self.orchestrator, "active_run_count", None)))
            else len(self._active_slot_runs)
        )
        slot_bids: list[int] = []
        for info in self._active_slot_runs.values():
            for sb in (info.get("backlog_ids") or ([info["backlog_id"]] if info.get("backlog_id") is not None else ())):
                slot_bids.append(int(sb))
        merged_active_bids = list(dict.fromkeys([*self._active_wave_backlog_ids, *slot_bids]))
        return {
            **self.config.to_dict(),
            "entity_id": ATHENA_ENTITY_ID,
            "name": "Athena",
            "title": "Prime Minister of Celestia",
            "architect_shade_id": ATHENA_ENTITY_ID,  # backwards-compatible label
            "architect_shade_name": "Athena (Prime Minister)",
            "auto_drain_active": self.is_auto_drain_active(),
            "summit_busy": self._summit_busy,
            "architect_busy": self._summit_busy,  # backwards-compatible alias
            "drainer_busy": self._drainer_busy,
            "open_count": len(open_items),
            "in_progress_count": len(in_prog_items),
            "blocked_count": len(blocked_items),
            "active_slots": active_slots,
            "max_slots": int(self.config.max_parallel_per_wave),
            "track_counts": track_counts,
            "active_wave_campaign_id": self._active_wave_campaign_id,
            "active_wave_backlog_ids": merged_active_bids,
            "summits_convened_total": self.summits_convened_total,
            "blueprints_approved_total": self.blueprints_approved_total,
            "blueprints_stocked_total": self.blueprints_approved_total,
            "waves_launched_total": self.waves_launched_total,
            "upgrades_merged_total": self.upgrades_merged_total,
            "items_quarantined_total": self.items_quarantined_total,
            "consecutive_failed_waves": self.consecutive_failed_waves,
            "consecutive_failed_runs": self.consecutive_failed_runs,
            "circuit_breaker_tripped": self.circuit_breaker_tripped,
            "circuit_breaker_reason": self.circuit_breaker_reason,
            "last_summit_at": self.last_summit_at,
            "last_summit_summary": self.last_summit_summary,
            "last_architect_summary": self.last_summit_summary,
            "last_wave_at": self.last_wave_at,
            "last_wave_summary": self.last_wave_summary,
            "latest_summit_summary": recent_summits[0].get("closing_decree") if recent_summits else "",
            "directives": list(self.directives),
            "recent_summits": recent_summits,
            "recent_pr_reviews": list(self.pr_reviews[:12]),
            "avg_pr_review_score": avg_pr_score,
            "evolution_fitness": dict(self._fitness_cache) if self._fitness_cache is not None else None,
            "codebase_health": {
                "health_score": health.get("health_score"),
                "total_prod_files": health.get("total_prod_files"),
                "total_prod_loc": health.get("total_prod_loc"),
                "monolith_count": health.get("monolith_count"),
                "critical_monolith_count": health.get("critical_monolith_count"),
                "island_count": health.get("island_count"),
                "monoliths": (health.get("monoliths") or [])[:8],
                "island_candidates": (health.get("island_candidates") or [])[:8],
                "shortcut_collisions": health.get("shortcut_collisions") or [],
                "route_collisions": health.get("route_collisions") or [],
            },
            "pile_items": pile_items,
        }
