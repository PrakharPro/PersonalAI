from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any
import uuid

from core.rsi.analyzer import RSIProposal, validate_proposal_safety
from core.rsi.athena.codebase_map import (
    classify_engineering_track,
    compute_track_quotas,
    scan_codebase_health,
)
from core.rsi.athena.frontier_scanner import (
    build_summit_frontier_packet,
    synthesize_evergreen_blueprints,
)
from core.rsi.athena.preflight import compile_athena_contract
from core.rsi.athena.saturation_and_epics import (
    infer_epic_metadata_for_blueprint,
    is_proposal_saturated,
    scan_next_epic_stages,
)
from core.rsi.capability_scorecard import evaluate_proposal_impact
from core.rsi.config import extract_json_dict, run_git_sync, sanitize_rsi_text
from core.rsi.conveyor import (
    _NEAR_DUP_JACCARD_THRESHOLD,
    _SAME_UI_RESOLVED_JACCARD_THRESHOLD,
    _blueprint_fingerprint,
    _classify_blueprint_domain,
    _primary_ui_tsx_files,
    detect_hallucinated_or_oversized_ui_spec,
    find_invalid_test_paths,
    is_invisible_bureaucracy_blueprint,
    title_similarity_jaccard,
)

logger = logging.getLogger("desktop_friend.rsi.athena.summit")

_SUMMIT_SAME_UI_JACCARD_THRESHOLD: float = 0.42

_COSMETIC_BADGE_FLUFF_RE = re.compile(
    r"\b(?:telemetry\s+badge|soft[\s-]?cap\s+(?:telemetry\s+)?badge|status\s+(?:badge|pill|indicator)|visibility\s+panel|budget\s+visibility\s+panel)\b",
    re.IGNORECASE,
)
_DECORATIVE_UI_PANE_RE = re.compile(
    r"\b(?:markdown\s+preview\s+pane|telemetry\s+pane|drill[\s-]?down\s+(?:telemetry\s+)?pane|drill[\s-]?down\s+visualizer|preview\s+pane|drama\s+preview)\b",
    re.IGNORECASE,
)
_ACTIVE_CAPABILITY_RE = re.compile(
    r"\b(?:click|execute|trigger|forge|automate|synapse|undo|rescue|spawn|compile|predict|dispatch|probe|repair)\b",
    re.IGNORECASE,
)


def _is_cosmetic_badge_fluff(prop: RSIProposal) -> bool:
    if not _COSMETIC_BADGE_FLUFF_RE.search(prop.title or ""):
        return False
    return not bool(_ACTIVE_CAPABILITY_RE.search(prop.proposed_architecture or ""))


def _is_pure_frontend_scope(files_in_scope: Sequence[str]) -> bool:
    non_test = [
        str(f).replace("\\", "/").strip().lower()
        for f in (files_in_scope or ())
        if str(f).strip() and not str(f).replace("\\", "/").strip().lower().startswith("tests/")
    ]
    return bool(non_test) and all(f.startswith("web/src/") for f in non_test)


def _is_decorative_ui_pane(prop: RSIProposal) -> bool:
    if not _is_pure_frontend_scope(prop.files_in_scope):
        return False
    return bool(_DECORATIVE_UI_PANE_RE.search(prop.title or ""))


def _is_self_refactor_rsi_split(prop: RSIProposal, track: str) -> bool:
    if track != "monolith_split":
        return False
    return any(
        str(f).replace("\\", "/").strip().lower().startswith("core/rsi/")
        for f in (prop.files_in_scope or ())
        if not str(f).replace("\\", "/").strip().lower().startswith("tests/")
    )

CABINET_ATTENDEES: tuple[dict[str, str], ...] = (
    {"id": "heavenly_principles", "name": "The Heavenly Principles", "role": "President · Sovereign Meta-Governor"},
    {"id": "reason", "name": "Logos", "role": "Shade of Reason · Deep Reasoning & Architecture"},
    {"id": "space", "name": "Asmoday", "role": "Shade of Space · Workspace, UI & Execution"},
    {"id": "time", "name": "Istaroth", "role": "Shade of Time · Memory, RAG & Checkpoints"},
    {"id": "life", "name": "Naberius", "role": "Shade of Life · Tools, Skills & Evolution"},
    {"id": "death", "name": "Ronova", "role": "Shade of Death · Security, Arena & Resilience"},
    {"id": "economy", "name": "Gremory", "role": "Shade of Economy · Tokens, Caching & Speed"},
)

_SUMMIT_SYSTEM_PROMPT = (
    "You are orchestrating an **Upgrade Cabinet Summit of Celestia**, convened and chaired by "
    "**Athena, Prime Minister of Celestia** (Sovereign Strategist & Master Architect — constitutionally independent "
    "of BOTH The Heavenly Principles and the Six Shades).\n\n"
    "SUMMIT PROCEDURE:\n"
    "1. **Fresh Domain Pitches:** All 7 attendees (The Heavenly Principles + Logos, Asmoday, Istaroth, Naberius, Ronova, Gremory) "
    "each pitch ONE **fresh, exciting, genuinely high-impact** upgrade strictly grounded in their assigned `attendee_frontier_dossiers`, "
    "`unsplit_monolith_clusters`, and the active `product_horizon_theme` (plus the User's pitch if provided).\n"
    "   - NEVER recycle titles or symbols listed in `do_not_repeat_recent_slugs`, `active_or_blocked_titles`, or `avoid_pass1_titles`!\n"
    "2. **Athena's Ruthless Triage & Verdict:** Athena evaluates every pitch against:\n"
    "   - Active `user_executive_directives` (TOP PRIORITY!),\n"
    "   - The de-baited `codebase_health` report, **`noosphere_frontiers`** (`cognitive_catalysts` & `instrument_blueprints`), **`synaptogenesis_catalysts`**, and **`iq_gauntlet`** (behavioral + anti-stub Red-Queen capability probes),\n"
    "   - The **Noosphere 45/35/15/5 Evolution Genome** `track_quotas` (`cognitive_intelligence` 45% test-time compute, failure autopsy, REM memory consolidation, claim falsification, real executable synthesis; `new_instruments` 35% AST call-graph, belief ledger, lab bench, venv introspector, secret-redacted local senses; `iq_gauntlet` 15% behavioral IQ probes; `monolith_split` 5% normal <=1 active split; Auto-25% MDL Diet <=2 active splits when health_score < 60),\n"
    "   - Strict bans: **NO self-refactoring `core/rsi/*`**, **NO echo-only forged tools returning static dicts**, **NO passive read-only telemetry-badge / status-pill / decorative markdown-preview UI panes**, "
    "MANDATORY **secret-redaction contract** on any new local sense (strip API keys, Bearer/JWT tokens, `.env` assignments, passwords; skip password managers), "
    "NO bloating >=2,000-line monoliths by >+120 net LOC, NO bloating 800-1,999-line files by >+180 net LOC, "
    "NO single new non-test module >360 LOC (450 for `monolith_split`), explicitly include a clean sibling/synapse module path in `files_in_scope` "
    "alongside a thin hook in the parent, declare explicit `entry_point_wiring`, NO island code, "
    "NO duplicate global shortcuts like `Ctrl+K`, NO invisible backend bureaucracy, and NO `.ts`/`.tsx` test files under `tests/` (ONLY `tests/test_*.py`!).\n"
    "3. **Parallel File-Disjoint Approvals:** Mark up to `requested_slots` genuinely exciting, **mutually file-disjoint** pitches as `APPROVED` "
    "(at most 1-2 `web/src/*` frontend blueprints per batch; the rest disjoint backend modules so 4-5 sliding slots run simultaneously!).\n\n"
    "Respond with ONLY a single raw JSON object (no markdown fences):\n"
    "{\n"
    '  "opening_statement": "Athena\'s concise 1-2 sentence opening gavel addressing the Cabinet.",\n'
    '  "pitches": [\n'
    "    {\n"
    '      "speaker_id": "time",\n'
    '      "speaker_name": "Istaroth",\n'
    '      "pitch_dialogue": "1-2 sentences in character pitching a concrete upgrade grounded in real files.",\n'
    '      "track": "wiring_polish",\n'
    '      "verdict": "APPROVED",\n'
    '      "athena_response": "Athena\'s sharp 1-2 sentence cross-examination and verdict rationale.",\n'
    '      "score": 8.8,\n'
    '      "blueprint": {\n'
    '        "slug": "wire-hybrid-rag-cache-live-chat",\n'
    '        "track": "wiring_polish",\n'
    '        "domain": "kiri_core",\n'
    '        "priority": 9,\n'
    '        "title": "Wire Hybrid RAG Context Cache into Live Chat Recall",\n'
    '        "problem_statement": "HybridContextCache.retrieve_context in core/brain.py has zero production callers.",\n'
    '        "user_value": "Faster live chat retrieval with visible cache-hit latency savings.",\n'
    '        "proposed_architecture": "Add a lean hook module in core/rag/live_cache_hook.py and wire a thin <=30 LOC call inside core/brain.py + deterministic pytest.",\n'
    '        "entry_point_wiring": "Call live_cache_hook.invalidate_on_chat_recall() inside HybridBrain.respond() live recall path.",\n'
    '        "files_in_scope": ["core/brain.py", "core/rag/live_cache_hook.py", "tests/test_live_rag_cache_wiring.py"],\n'
    '        "acceptance_criteria": ["Live chat retrieval calls retrieve_context()", "Deterministic pytest passes"],\n'
    '        "touches_overlay": false\n'
    "      }\n"
    "    }\n"
    "  ],\n"
    '  "closing_decree": "Athena\'s crisp 1-2 sentence closing summary of approved work and rejected fluff."\n'
    "}"
)


def _utc_now_iso(now_utc: datetime | None = None) -> str:
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_blueprint_paths(files_in_scope: Sequence[str], repo_root: Path) -> tuple[str, ...]:
    """Auto-heal directory typos ONLY when zero non-test files exist on disk and a basename uniquely matches."""
    cleaned = [str(f).replace("\\", "/").strip() for f in (files_in_scope or ()) if str(f).strip()]
    non_tests = [f for f in cleaned if not f.lower().startswith("tests/")]
    if not non_tests or any((repo_root / f).exists() for f in non_tests):
        return tuple(cleaned)
    basename_hits: dict[str, list[str]] = {}
    for sub in ("core", "plugins", "web/src"):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                rel = p.relative_to(repo_root).as_posix()
                basename_hits.setdefault(p.name.lower(), []).append(rel)
    resolved: list[str] = []
    for f in cleaned:
        if f.lower().startswith("tests/") or (repo_root / f).exists():
            resolved.append(f)
            continue
        matches = basename_hits.get(Path(f).name.lower(), [])
        resolved.append(matches[0] if len(matches) == 1 else f)
    return tuple(resolved)


class UpgradeCabinetSummitRunner:
    """Convenes Celestia Upgrade Cabinet Summits chaired by Athena with persistent transcripts & triage."""

    def __init__(
        self,
        *,
        repo_root: Path,
        memory: Any,
        brain: Any = None,
        simulation_arena: Any = None,
        celestia_autonomy: Any = None,
        summits_path: Path | None = None,
        summit_runner: Callable[..., Any] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.memory = memory
        self.brain = brain
        self.simulation_arena = simulation_arena
        self.celestia_autonomy = celestia_autonomy
        self.summits_path = summits_path or (self.repo_root / "data" / "athena_summits.jsonl")
        self._summit_runner = summit_runner

    def list_summits(self, *, limit: int = 12) -> list[dict[str, Any]]:
        if not self.summits_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            for line in self.summits_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except json.JSONDecodeError:
                    continue
        except OSError:
            return []
        rows.reverse()
        return rows[: max(1, min(50, int(limit)))]

    def _append_summit(self, record: dict[str, Any]) -> None:
        self.summits_path.parent.mkdir(parents=True, exist_ok=True)
        with self.summits_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _current_head_sha(self) -> str:
        try:
            proc = run_git_sync(self.repo_root, ["rev-parse", "HEAD"], timeout_s=8.0)
            if proc.returncode == 0:
                return (proc.stdout or "").strip()
        except Exception:
            pass
        return ""

    def revalidate_pile_against_head(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """Auto-prune invalid .tsx test specs, hallucinated creates, resolved duplicates, and excess blocked items."""
        if self.memory is None or not hasattr(self.memory, "list_rsi_backlog"):
            return {"pruned": 0, "checked": 0}
        open_items = list(self.memory.list_rsi_backlog(status="open", limit=40) or [])
        resolved_items = list(self.memory.list_rsi_backlog(status="resolved", limit=40) or [])
        blocked_items = list(self.memory.list_rsi_backlog(status="blocked", limit=20) or [])
        merged_runs = (
            list(self.memory.list_rsi_runs(status="merged", limit=25) or [])
            if hasattr(self.memory, "list_rsi_runs")
            else []
        )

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
        resolved_ui_entries = [
            (str(it.get("title") or "").strip(), _primary_ui_tsx_files(it.get("suggested_files") or ()))
            for it in resolved_items
            if _primary_ui_tsx_files(it.get("suggested_files") or ())
        ]

        pruned = 0
        for it in open_items:
            bid = int(it["id"])
            ev = dict(it.get("evidence") or {}) if isinstance(it.get("evidence"), Mapping) else {}
            bp = ev.get("blueprint") if isinstance(ev.get("blueprint"), Mapping) else {}
            bp_slug = str(bp.get("slug") or "").strip().lower()
            it_title = str(it.get("title") or "").strip()
            files = [str(f).replace("\\", "/").strip() for f in (it.get("suggested_files") or ()) if str(f).strip()]
            item_test_files = {f.lower() for f in files if f.lower().startswith("tests/test_")}
            item_ui_tsx = _primary_ui_tsx_files(files)

            bad_tests = bool(find_invalid_test_paths(files))
            is_near_merged = any(title_similarity_jaccard(it_title, mt) >= _NEAR_DUP_JACCARD_THRESHOLD for mt in resolved_titles)
            is_same_ui_dup = bool(
                item_ui_tsx
                and any(
                    (item_ui_tsx & r_tsx) and title_similarity_jaccard(it_title, r_title) >= _SAME_UI_RESOLVED_JACCARD_THRESHOLD
                    for r_title, r_tsx in resolved_ui_entries
                )
            )
            if (
                bad_tests
                or (bp_slug and bp_slug in merged_slugs)
                or (it_title.lower() in resolved_titles_low)
                or is_near_merged
                or is_same_ui_dup
                or bool(item_test_files & resolved_test_files)
            ):
                self.memory.update_rsi_backlog_item(bid, status="dismissed", now=now_utc)
                pruned += 1
                continue
            src_files = [f for f in files if not f.lower().startswith("tests/")]
            if src_files and all(not (self.repo_root / f).exists() for f in src_files):
                self.memory.update_rsi_backlog_item(bid, status="dismissed", now=now_utc)
                pruned += 1
                continue

        head_sha_now = self._current_head_sha()
        unmet_epic_ids = {str(e.get("epic_id") or "") for e in scan_next_epic_stages(self.repo_root) if e.get("epic_id")}
        pardoned = 0
        kept_blocked: list[dict[str, Any]] = []
        for b_item in blocked_items:
            b_ev = dict(b_item.get("evidence") or {}) if isinstance(b_item.get("evidence"), Mapping) else {}
            b_bp = b_ev.get("blueprint") if isinstance(b_ev.get("blueprint"), Mapping) else {}
            b_files = b_item.get("suggested_files") or b_bp.get("files_in_scope") or ()
            inferred = infer_epic_metadata_for_blueprint(
                files_in_scope=b_files,
                slug=str(b_bp.get("slug") or ""),
                title=str(b_item.get("title") or ""),
            )
            b_epic_id = str(b_ev.get("epic_id") or b_bp.get("epic_id") or (inferred["epic_id"] if inferred else "")).strip()
            recorded_head = str(b_ev.get("last_failed_head_sha") or b_ev.get("base_head_sha") or b_bp.get("base_head_sha") or "").strip()
            missing_epic_stamp = bool(inferred and not b_ev.get("epic_id"))
            if b_epic_id and b_epic_id in unmet_epic_ids and (missing_epic_stamp or (head_sha_now and recorded_head != head_sha_now)):
                self.memory.update_rsi_backlog_item(int(b_item["id"]), status="dismissed", now=now_utc)
                pardoned += 1
                continue
            kept_blocked.append(b_item)
        blocked_items = kept_blocked

        if len(blocked_items) > 3:
            ordered = sorted(blocked_items, key=lambda x: str(x.get("updated_at") or ""))
            for old_b in ordered[: len(blocked_items) - 3]:
                self.memory.update_rsi_backlog_item(int(old_b["id"]), status="dismissed", now=now_utc)
                pruned += 1

        return {"pruned": pruned, "pardoned": pardoned, "checked": len(open_items)}

    async def convene_summit(
        self,
        *,
        high_watermark: int = 12,
        max_new_per_summit: int = 6,
        track_weights: Mapping[str, float] | None = None,
        directives: Sequence[Mapping[str, Any]] = (),
        recent_pr_reviews: Sequence[Mapping[str, Any]] = (),
        user_pitch: str = "",
        trigger: str = "manual",
        theme_cursor: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Convene an Upgrade Cabinet Summit with frontier dossiers, Pass-2 retry, and Evergreen fallback."""
        if self.memory is None or not hasattr(self.memory, "list_rsi_backlog"):
            return {"ok": False, "stocked": 0, "error": "MemoryStore unavailable"}

        reval = await asyncio.to_thread(self.revalidate_pile_against_head, now_utc=now_utc)
        open_items = list(await asyncio.to_thread(self.memory.list_rsi_backlog, status="open", limit=40) or [])
        in_prog_items = list(await asyncio.to_thread(self.memory.list_rsi_backlog, status="in_progress", limit=20) or [])
        blocked_items = list(await asyncio.to_thread(self.memory.list_rsi_backlog, status="blocked", limit=20) or [])
        resolved_items = list(await asyncio.to_thread(self.memory.list_rsi_backlog, status="resolved", limit=40) or [])
        recent_merged = (
            list(await asyncio.to_thread(self.memory.list_rsi_runs, status="merged", limit=15) or [])
            if hasattr(self.memory, "list_rsi_runs")
            else []
        )
        ready_runs = (
            list(await asyncio.to_thread(self.memory.list_rsi_runs, status="ready_to_merge", limit=15) or [])
            if hasattr(self.memory, "list_rsi_runs")
            else []
        )

        eff_high = max(1, min(20, int(high_watermark)))
        active_items = [*open_items, *in_prog_items]
        # Lookahead ready-buffer: measure open items waiting ahead of running slots!
        slots_needed = max(0, eff_high - len(open_items))
        if slots_needed <= 0 and not user_pitch.strip():
            return {
                "ok": True,
                "skipped": True,
                "reason": "pile_at_watermark",
                "stocked": 0,
                "open_count": len(open_items),
                "in_progress_count": len(in_prog_items),
                "next_theme_cursor": int(theme_cursor),
                "revalidated": reval,
            }

        batch_target = min(max(1, slots_needed), max(1, int(max_new_per_summit)))
        health_map = await asyncio.to_thread(scan_codebase_health, self.repo_root, max_monoliths=10, max_islands=12)
        mdl_diet_active = int(health_map.get("health_score") or 100) < 60
        max_active_splits = 2 if mdl_diet_active else 1
        eff_weights = (
            {"cognitive_intelligence": 0.40, "new_instruments": 0.20, "iq_gauntlet": 0.15, "monolith_split": 0.25}
            if mdl_diet_active
            else track_weights
        )
        track_quotas = compute_track_quotas(active_items, slots_to_fill=batch_target, weights=eff_weights)

        arena_vulns: list[dict[str, Any]] = []
        if self.simulation_arena is not None and hasattr(self.simulation_arena, "list_runs"):
            try:
                for ar in (self.simulation_arena.list_runs(limit=5) or []):
                    if str(ar.get("verdict") or "").upper() == "VULNERABLE" or ar.get("probe_passed") is False:
                        arena_vulns.append({"target": ar.get("target"), "verdict": ar.get("verdict")})
            except Exception:
                pass

        blackboard_items: list[str] = []
        bb = getattr(self.celestia_autonomy, "blackboard", None)
        if bb is not None and hasattr(bb, "list_items"):
            try:
                for b in (bb.list_items(status="open", limit=6) or []):
                    blackboard_items.append(f"[{b.get('id')}] ({b.get('kind')}) {str(b.get('title') or '')[:100]}")
            except Exception:
                pass

        def _build_context(pkt: Mapping[str, Any], *, avoid_titles: Sequence[str] = ()) -> dict[str, Any]:
            ctx: dict[str, Any] = {
                "chair": "Athena — Prime Minister of Celestia",
                "attendees": list(CABINET_ATTENDEES),
                "requested_slots": batch_target,
                "track_quotas": track_quotas,
                "product_horizon_theme": pkt.get("product_horizon_theme"),
                "noosphere_frontiers": pkt.get("noosphere_frontiers"),
                "saturation_ledger": pkt.get("saturation_ledger"),
                "next_epic_stages": pkt.get("next_epic_stages"),
                "synaptogenesis_catalysts": pkt.get("synaptogenesis_catalysts"),
                "synapse_density_pct": pkt.get("synapse_density_pct"),
                "iq_gauntlet": pkt.get("iq_gauntlet"),
                "attendee_frontier_dossiers": pkt.get("attendee_frontier_dossiers"),
                "unsplit_monolith_clusters": pkt.get("unsplit_monolith_clusters"),
                "fresh_unexplored_files": pkt.get("fresh_unexplored_files"),
                "user_executive_directives": [str(d.get("text") or "") for d in directives if str(d.get("text") or "").strip()][:8],
                "user_pitch": sanitize_rsi_text(user_pitch, max_len=600) if user_pitch.strip() else "",
                "codebase_health": pkt.get("debaited_health"),
                "active_or_blocked_titles": [
                    f"#{it.get('id')} ({it.get('status')}) {str(it.get('title') or '')[:80]}"
                    for it in (*active_items, *blocked_items)[:12]
                ],
                "do_not_repeat_recent_slugs": [
                    str(r.get("slug") or "") for r in (*ready_runs, *recent_merged)[:15] if str(r.get("slug") or "").strip()
                ],
                "arena_vulnerable_targets": arena_vulns[:4],
                "blackboard_open_items": blackboard_items[:6],
            }
            if avoid_titles:
                ctx["avoid_pass1_titles"] = list(avoid_titles)[:8]
            return ctx

        async def _invoke_llm(ctx: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
            err = ""
            if callable(self._summit_runner):
                try:
                    res = self._summit_runner(context=ctx, prompt=_SUMMIT_SYSTEM_PROMPT)
                    if asyncio.iscoroutine(res):
                        res = await res
                    if isinstance(res, Mapping):
                        return dict(res), ""
                    if isinstance(res, str):
                        parsed = extract_json_dict(res)
                        if isinstance(parsed, Mapping):
                            return dict(parsed), ""
                except Exception as exc:
                    err = str(exc)
            elif self.brain is not None:
                json_caller = getattr(self.brain, "call_structured_json", None) or getattr(self.brain, "call_deepseek_json", None)
                if callable(json_caller):
                    try:
                        resp = await json_caller(
                            [
                                {"role": "system", "content": _SUMMIT_SYSTEM_PROMPT},
                                {"role": "user", "content": json.dumps(ctx, ensure_ascii=True)},
                            ],
                            timeout_s=95.0,
                        )
                        if isinstance(resp, Mapping) and isinstance(resp.get("data"), Mapping):
                            return dict(resp["data"]), ""
                    except Exception as exc:
                        err = f"Summit LLM call failed ({type(exc).__name__}: {exc})"
                        logger.warning("Athena Upgrade Cabinet Summit failed: %s", err)
            return None, err

        cur_cursor = max(0, int(theme_cursor))
        packet = await asyncio.to_thread(
            build_summit_frontier_packet,
            self.repo_root,
            health_map=health_map,
            active_items=active_items,
            blocked_items=blocked_items,
            resolved_items=resolved_items,
            recent_merged=recent_merged,
            theme_cursor=cur_cursor,
        )
        raw_summit, last_err = await _invoke_llm(_build_context(packet))
        cur_cursor += 1

        existing_fps = {str(it.get("fingerprint") or "") for it in (*active_items, *blocked_items)}
        existing_titles = {str(it.get("title") or "").strip().lower() for it in (*active_items, *blocked_items)}
        known_titles: list[str] = [
            *(str(it.get("title") or "") for it in (*active_items, *blocked_items, *resolved_items)),
            *(str(r.get("title") or "") for r in (*ready_runs, *recent_merged)),
        ]
        known_tests = {
            str(f).replace("\\", "/").strip().lower()
            for it in (*active_items, *blocked_items, *resolved_items)
            for f in (it.get("suggested_files") or ())
            if str(f).replace("\\", "/").strip().lower().startswith("tests/test_")
        }
        resolved_ui_entries = [
            (str(it.get("title") or "").strip(), _primary_ui_tsx_files(it.get("suggested_files") or ()))
            for it in resolved_items
            if _primary_ui_tsx_files(it.get("suggested_files") or ())
        ]
        head_sha = await asyncio.to_thread(self._current_head_sha)

        recorded_pitches: list[dict[str, Any]] = []
        stocked_items: list[dict[str, Any]] = []
        rejected_reasons: list[str] = []
        summit_id = f"summit_{uuid.uuid4().hex[:8]}"

        active_split_count = sum(
            1
            for it in active_items
            if classify_engineering_track(
                title=str(it.get("title") or ""),
                problem_statement=str(it.get("problem_statement") or ""),
                files_in_scope=it.get("suggested_files") or (),
                explicit_track=str(
                    ((it.get("evidence") or {}) if isinstance(it.get("evidence"), Mapping) else {}).get("track") or ""
                ),
            )
            == "monolith_split"
        )
        active_pure_fe_count = sum(
            1
            for it in active_items
            if _is_pure_frontend_scope(it.get("suggested_files") or ())
        )

        async def _evaluate_and_stock_pitches(raw_pitches_in: Sequence[Any]) -> None:
            nonlocal active_split_count, active_pure_fe_count
            for raw_p in raw_pitches_in:
                if not isinstance(raw_p, Mapping):
                    continue
                speaker_id = str(raw_p.get("speaker_id") or "unknown").strip().lower()
                speaker_name = str(raw_p.get("speaker_name") or speaker_id).strip()
                pitch_dialogue = sanitize_rsi_text(raw_p.get("pitch_dialogue") or "", max_len=420, single_line=True)
                athena_resp = sanitize_rsi_text(raw_p.get("athena_response") or "", max_len=420, single_line=True)
                raw_verdict = str(raw_p.get("verdict") or "DEFERRED").strip().upper()
                if raw_verdict not in ("APPROVED", "DEFERRED", "REJECTED"):
                    raw_verdict = "DEFERRED"
                try:
                    pitch_score = max(0.0, min(10.0, float(raw_p.get("score", 7.0))))
                except (TypeError, ValueError):
                    pitch_score = 7.0

                raw_bp = dict(raw_p["blueprint"]) if isinstance(raw_p.get("blueprint"), Mapping) else None
                if raw_bp is not None and raw_bp.get("files_in_scope"):
                    raw_bp["files_in_scope"] = list(_resolve_blueprint_paths(raw_bp["files_in_scope"], self.repo_root))
                track = classify_engineering_track(
                    title=str((raw_bp or {}).get("title") or pitch_dialogue),
                    problem_statement=str((raw_bp or {}).get("problem_statement") or ""),
                    proposed_architecture=str((raw_bp or {}).get("proposed_architecture") or ""),
                    files_in_scope=(raw_bp or {}).get("files_in_scope") or (),
                    explicit_track=str(raw_p.get("track") or (raw_bp or {}).get("track") or ""),
                )

                final_verdict = raw_verdict
                queued_backlog_id: int | None = None
                gate_note = ""

                if raw_verdict == "APPROVED" and raw_bp is not None and len(stocked_items) < max(1, slots_needed):
                    try:
                        prop = RSIProposal.from_mapping(raw_bp, fallback_problem=str(raw_bp.get("title") or pitch_dialogue))
                    except Exception as exc:
                        prop = None
                        gate_note = f"invalid_schema:{exc}"

                    if prop is not None:
                        safe_ok, safe_reason = validate_proposal_safety(prop)
                        bad_tests = find_invalid_test_paths(prop.files_in_scope)
                        non_test_files = [f for f in prop.files_in_scope if not f.replace("\\", "/").lower().startswith("tests/")]
                        spec_defect = detect_hallucinated_or_oversized_ui_spec(prop, self.repo_root)
                        is_bur, bur_reason = is_invisible_bureaucracy_blueprint(prop, repo_root=self.repo_root)
                        fp = _blueprint_fingerprint(prop.slug, prop.files_in_scope, prop.title)
                        cand_tests = {
                            str(f).replace("\\", "/").strip().lower()
                            for f in prop.files_in_scope
                            if str(f).replace("\\", "/").strip().lower().startswith("tests/test_")
                        }
                        cand_ui_tsx = _primary_ui_tsx_files(prop.files_in_scope)
                        near_dup = next(
                            (kt for kt in known_titles if title_similarity_jaccard(prop.title, kt) >= _NEAR_DUP_JACCARD_THRESHOLD),
                            None,
                        )
                        same_ui_dup = (
                            next(
                                (
                                    rt
                                    for rt, r_tsx in resolved_ui_entries
                                    if (cand_ui_tsx & r_tsx) and title_similarity_jaccard(prop.title, rt) >= _SUMMIT_SAME_UI_JACCARD_THRESHOLD
                                ),
                                None,
                            )
                            if cand_ui_tsx
                            else None
                        )
                        impact = evaluate_proposal_impact(
                            prop,
                            has_telemetry_evidence=bool(arena_vulns or blackboard_items or track != "feature"),
                            explicit_user_goal=user_pitch,
                        )

                        sat_ledger = packet.get("saturation_ledger") if isinstance(packet.get("saturation_ledger"), Mapping) else {}
                        is_sat, sat_reason = is_proposal_saturated(
                            prop.files_in_scope,
                            sat_ledger,
                            is_epic=bool(raw_bp.get("epic_id")),
                            is_darwin_fix=str(prop.slug).startswith("darwin-"),
                            has_user_pitch=bool(user_pitch.strip()),
                        )

                        if not safe_ok:
                            gate_note = f"unsafe:{safe_reason}"
                        elif is_sat:
                            gate_note = sat_reason
                        elif not prop.files_in_scope:
                            gate_note = "no_files_in_scope"
                        elif _is_self_refactor_rsi_split(prop, track):
                            gate_note = "self_refactor_banned:core/rsi/* cannot be scheduled for monolith_split"
                        elif track == "monolith_split" and active_split_count >= max_active_splits:
                            gate_note = f"split_quota_full:max {max_active_splits} active monolith_split allowed in queue"
                        elif track in ("feature", "wiring_polish", "new_instruments") and _is_cosmetic_badge_fluff(prop):
                            gate_note = "cosmetic_badge_rejected:passive badge/indicator fluff without active action"
                        elif not user_pitch.strip() and _is_decorative_ui_pane(prop):
                            gate_note = "decorative_ui_rejected:passive frontend pane without backend intelligence/instrument"
                        elif not user_pitch.strip() and _is_pure_frontend_scope(prop.files_in_scope) and active_pure_fe_count >= 1:
                            gate_note = "frontend_quota_full:max 1 active pure-frontend blueprint unless user-requested"
                        elif bad_tests:
                            gate_note = f"invalid_test_path:{bad_tests[0]}"
                        elif non_test_files and not any((self.repo_root / f).exists() for f in non_test_files):
                            gate_note = "missing_target_files"
                        elif spec_defect:
                            gate_note = spec_defect
                        elif is_bur and track == "feature":
                            gate_note = f"bureaucracy_rejected:{bur_reason}"
                        elif not impact.get("accepted", False) and track == "feature":
                            gate_note = f"janitor_rejected:{impact.get('reason', '')}"
                        elif fp in existing_fps or prop.title.strip().lower() in existing_titles:
                            gate_note = "duplicate"
                        elif cand_tests & known_tests:
                            gate_note = "duplicate_test_target"
                        elif near_dup is not None:
                            gate_note = f"near_duplicate:{near_dup[:50]}"
                        elif same_ui_dup is not None:
                            gate_note = f"near_duplicate_same_ui:{same_ui_dup[:50]}"
                        else:
                            domain = _classify_blueprint_domain(
                                prop.files_in_scope,
                                prop.title,
                                str(raw_bp.get("domain") or ""),
                            )
                            try:
                                prio = max(5, min(10, int(raw_bp.get("priority", 8))))
                            except (TypeError, ValueError):
                                prio = 8
                            epic_id = raw_bp.get("epic_id")
                            stage_index = raw_bp.get("stage_index")
                            stage_total = raw_bp.get("stage_total")
                            if not epic_id:
                                inferred_epic = infer_epic_metadata_for_blueprint(
                                    files_in_scope=prop.files_in_scope,
                                    slug=prop.slug,
                                    title=prop.title,
                                )
                                if inferred_epic is not None:
                                    epic_id = inferred_epic["epic_id"]
                                    stage_index = inferred_epic["stage_index"]
                                    stage_total = inferred_epic["stage_total"]
                                    prio = max(prio, 10)
                            bp_dict = prop.to_dict()
                            bp_dict["domain"] = domain
                            bp_dict["track"] = track
                            bp_dict["base_head_sha"] = head_sha
                            bp_dict["summit_id"] = summit_id
                            bp_dict["proposer_id"] = speaker_id
                            if epic_id:
                                bp_dict["epic_id"] = epic_id
                                bp_dict["stage_index"] = stage_index
                                bp_dict["stage_total"] = stage_total
                            explicit_wiring = prop.entry_point_wiring or sanitize_rsi_text(
                                raw_bp.get("entry_point_wiring") or "",
                                max_len=600,
                                single_line=True,
                            )
                            if explicit_wiring:
                                bp_dict["entry_point_wiring"] = explicit_wiring
                            bp_dict["athena_contract"] = compile_athena_contract(self.repo_root, bp_dict, track=track)

                            saved = await asyncio.to_thread(
                                self.memory.upsert_rsi_backlog_item,
                                fingerprint=fp,
                                title=prop.title,
                                problem_statement=prop.problem_statement,
                                source="athena_chancellery",
                                priority=prio,
                                suggested_files=list(prop.files_in_scope),
                                evidence={
                                    "domain": domain,
                                    "track": track,
                                    "summit_id": summit_id,
                                    "proposer_id": speaker_id,
                                    "proposer_name": speaker_name,
                                    "athena_score": pitch_score,
                                    "base_head_sha": head_sha,
                                    "strikes": 0,
                                    "epic_id": epic_id,
                                    "stage_index": stage_index,
                                    "stage_total": stage_total,
                                    "blueprint": bp_dict,
                                },
                                now=now_utc,
                            )
                            queued_backlog_id = int(saved["id"])
                            existing_fps.add(fp)
                            existing_titles.add(prop.title.strip().lower())
                            known_titles.append(prop.title)
                            known_tests.update(cand_tests)
                            if track == "monolith_split":
                                active_split_count += 1
                            if _is_pure_frontend_scope(prop.files_in_scope):
                                active_pure_fe_count += 1
                            stocked_items.append(saved)

                    if gate_note:
                        final_verdict = "REJECTED"
                        rejected_reasons.append(f"{speaker_id}:{gate_note}")
                        athena_resp = f"{athena_resp} [Static Charter Reject: {gate_note}]".strip()

                recorded_pitches.append(
                    {
                        "speaker_id": speaker_id,
                        "speaker_name": speaker_name,
                        "pitch_dialogue": pitch_dialogue,
                        "title": str((raw_bp or {}).get("title") or pitch_dialogue[:100]),
                        "track": track,
                        "verdict": final_verdict,
                        "score": round(pitch_score, 1),
                        "athena_response": athena_resp,
                        "queued_backlog_id": queued_backlog_id,
                        "files_in_scope": list((raw_bp or {}).get("files_in_scope") or [])[:5],
                    }
                )

        if isinstance(raw_summit, Mapping):
            raw_pitches = raw_summit.get("pitches")
            await _evaluate_and_stock_pitches(raw_pitches if isinstance(raw_pitches, list) else [])

        # Pass 2: Focused Frontier Retry on next Product Horizon theme if yield is low
        if len(stocked_items) < 2 and len(open_items) < 2 and slots_needed >= 2 and (callable(self._summit_runner) or self.brain is not None):
            avoid_titles = [str(p.get("title") or "") for p in recorded_pitches if p.get("verdict") == "REJECTED" and p.get("title")]
            packet_p2 = await asyncio.to_thread(
                build_summit_frontier_packet,
                self.repo_root,
                health_map=health_map,
                active_items=[*active_items, *stocked_items],
                blocked_items=blocked_items,
                resolved_items=resolved_items,
                recent_merged=recent_merged,
                theme_cursor=cur_cursor,
            )
            raw_summit_p2, err_p2 = await _invoke_llm(_build_context(packet_p2, avoid_titles=avoid_titles))
            cur_cursor += 1
            if isinstance(raw_summit_p2, Mapping):
                raw_summit = raw_summit or raw_summit_p2
                p2_pitches = raw_summit_p2.get("pitches")
                await _evaluate_and_stock_pitches(p2_pitches if isinstance(p2_pitches, list) else [])
                packet = packet_p2
            elif err_p2 and not last_err:
                last_err = err_p2

        # Auto-MDL Diet injection: when health_score < 60 and queue has 0 active splits, inject 1 deterministic extraction
        evergreen_synthesized_count = 0
        if (
            mdl_diet_active
            and active_split_count == 0
            and len(stocked_items) < max_new_per_summit
            and packet.get("unsplit_monolith_clusters")
        ):
            mdl_bps = await asyncio.to_thread(
                synthesize_evergreen_blueprints,
                self.repo_root,
                packet=packet,
                existing_fps=set(existing_fps),
                existing_titles_low=set(existing_titles),
                known_titles=list(known_titles),
                needed=6,
            )
            mdl_splits = [bp for bp in mdl_bps if bp.get("track") == "monolith_split"][:1]
            if mdl_splits:
                before_mdl = len(stocked_items)
                await _evaluate_and_stock_pitches(
                    [
                        {
                            "speaker_id": "athena",
                            "speaker_name": "Athena (Auto-MDL Diet)",
                            "pitch_dialogue": f"Auto-MDL Diet extraction: {bp['title']}",
                            "track": "monolith_split",
                            "verdict": "APPROVED",
                            "score": 8.4,
                            "athena_response": "Injected under Auto-25% MDL Diet because codebase health_score < 60 and 0 monolith splits were queued.",
                            "blueprint": bp,
                        }
                        for bp in mdl_splits
                    ]
                )
                evergreen_synthesized_count += len(stocked_items) - before_mdl

        # Pass 3: Deterministic AST Evergreen Synthesizer fallback so open queue never stays empty!
        if len(open_items) + len(stocked_items) == 0 and slots_needed > 0:
            synth_bps = await asyncio.to_thread(
                synthesize_evergreen_blueprints,
                self.repo_root,
                packet=packet,
                existing_fps=set(existing_fps),
                existing_titles_low=set(existing_titles),
                known_titles=list(known_titles),
                needed=min(4, slots_needed),
            )
            if synth_bps:
                synth_pitches = [
                    {
                        "speaker_id": "athena",
                        "speaker_name": "Athena (Evergreen Frontier)",
                        "pitch_dialogue": f"Evergreen fallback blueprint: {bp['title']}",
                        "track": bp.get("track", "wiring_polish"),
                        "verdict": "APPROVED",
                        "score": 8.0,
                        "athena_response": "Synthesized deterministically from live AST/frontier scan so sliding pool stays fed.",
                        "blueprint": bp,
                    }
                    for bp in synth_bps
                ]
                before_cnt = len(stocked_items)
                await _evaluate_and_stock_pitches(synth_pitches)
                evergreen_synthesized_count += len(stocked_items) - before_cnt

        if not isinstance(raw_summit, Mapping) and not stocked_items:
            return {
                "ok": False,
                "stocked": 0,
                "error": last_err or "Upgrade Cabinet Summit returned no valid structured transcript.",
                "next_theme_cursor": cur_cursor,
                "revalidated": reval,
            }

        theme_title = str((packet.get("product_horizon_theme") or {}).get("title") or "")
        summit_record: dict[str, Any] = {
            "id": summit_id,
            "created_at": _utc_now_iso(now_utc),
            "trigger": trigger,
            "horizon_theme": theme_title,
            "evergreen_synthesized_count": evergreen_synthesized_count,
            "user_pitch": sanitize_rsi_text(user_pitch, max_len=300, single_line=True) if user_pitch.strip() else "",
            "opening_statement": sanitize_rsi_text(
                (raw_summit or {}).get("opening_statement") or "Athena convenes the Upgrade Cabinet of Celestia.",
                max_len=320,
                single_line=True,
            ),
            "closing_decree": sanitize_rsi_text(
                (raw_summit or {}).get("closing_decree")
                or f"Summit concluded: {len(stocked_items)} blueprint(s) approved into the engineering queue.",
                max_len=360,
                single_line=True,
            ),
            "track_quotas": track_quotas,
            "health_score": health_map.get("health_score"),
            "approved_count": len(stocked_items),
            "deferred_count": sum(1 for p in recorded_pitches if p["verdict"] == "DEFERRED"),
            "rejected_count": sum(1 for p in recorded_pitches if p["verdict"] == "REJECTED"),
            "pitches": recorded_pitches,
        }
        await asyncio.to_thread(self._append_summit, summit_record)

        return {
            "ok": True,
            "summit": summit_record,
            "stocked": len(stocked_items),
            "evergreen_synthesized_count": evergreen_synthesized_count,
            "items": stocked_items,
            "rejected": rejected_reasons,
            "open_count": len(open_items) + len(stocked_items),
            "next_theme_cursor": cur_cursor,
            "revalidated": reval,
        }
