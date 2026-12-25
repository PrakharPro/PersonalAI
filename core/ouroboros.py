from __future__ import annotations

import asyncio
from collections.abc import Mapping
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier

logger = logging.getLogger("desktop_friend.ouroboros")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUROBOROS_PATH = PROJECT_ROOT / "data" / "ouroboros_cycles.json"

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_EPHEMERAL_INTERNAL_PLAYBOOK_RE = re.compile(
    r"(?:\b(?:mtg|bb|ov|run|trial)-[0-9a-f]{6,}\b"
    r"|\bexecute\s+accord\b"
    r"|\bobjective\s*:\s*audit\b"
    r"|\blockdown\s+l-?\d"
    r"|\bby\s+order\s+of\s+the\s+heavenly\s+principles\b)",
    re.IGNORECASE,
)


def _is_ephemeral_internal_playbook(title: str, trigger_pattern: str = "") -> bool:
    """Reject one-off meeting/audit/accord UUID playbooks from crystallizing into permanent skills."""
    blob = f"{title or ''} {trigger_pattern or ''}".strip()
    return bool(blob and _EPHEMERAL_INTERNAL_PLAYBOOK_RE.search(blob))


def _slugify(text: str) -> str:
    clean = _SLUG_RE.sub("-", str(text or "").strip().lower()).strip("-")
    return clean[:48] or "learned-sop"


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


async def _call_flexible(fn: Any, **kwargs: Any) -> Any:
    """Invoke sync or async callable with only the kwargs its signature accepts."""
    call_kwargs = dict(kwargs)
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            call_kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        pass
    if inspect.iscoroutinefunction(fn):
        return await fn(**call_kwargs)
    res = await asyncio.to_thread(fn, **call_kwargs)
    return await _maybe_await(res)


class OuroborosEngine:
    """Closed-Loop Self-Sustaining Metabolism & Evolution Daemon unifying Recall, Learning, Evolver, Skills, Immune & Sentinel."""

    def __init__(
        self,
        *,
        cycles_path: Path | str = DEFAULT_OUROBOROS_PATH,
        bus: Any = None,
        state: Any = None,
        brain: Any = None,
        recall_engine: Any = None,
        experience_engine: Any = None,
        indexer: Any = None,
        prompt_evolver: Any = None,
        telemetry_engine: Any = None,
        skill_manager: Any = None,
        immune_system: Any = None,
        sentinel: Any = None,
        memory_store: Any = None,
        tool_registry: Any = None,
        foresight_engine: Any = None,
        simulation_arena: Any = None,
        repo_root: Path | str | None = None,
        cadence_s: float = 1800.0,
        enabled: bool = True,
        max_cycles: int = 40,
    ) -> None:
        self._cycles_path = Path(cycles_path)
        self._bus = bus
        self._state = state
        self._brain = brain
        self._recall_engine = recall_engine
        self._experience_engine = experience_engine
        self._indexer = indexer
        self._prompt_evolver = prompt_evolver
        self._telemetry_engine = telemetry_engine
        self._skill_manager = skill_manager
        self._immune_system = immune_system
        self._sentinel = sentinel
        self._memory_store = memory_store
        self._tool_registry = tool_registry
        self._foresight_engine = foresight_engine
        self._simulation_arena = simulation_arena
        self._repo_root = Path(repo_root).resolve() if repo_root else PROJECT_ROOT
        self._cadence_s = max(30.0, float(cadence_s or 1800.0))
        self._enabled = bool(enabled)
        self._max_cycles = max(10, int(max_cycles))

        self._cycles: list[dict[str, Any]] = []
        self._cumulative: dict[str, int] = {
            "facts_linked": 0,
            "domains_evolved": 0,
            "skills_synthesized": 0,
            "issues_healed": 0,
            "rollbacks_triggered": 0,
        }
        self._running_cycle = False
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._load()

    def _load(self) -> None:
        if not self._cycles_path.is_file():
            return
        try:
            raw = json.loads(self._cycles_path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                self._enabled = bool(raw.get("enabled", self._enabled))
                self._cadence_s = max(30.0, float(raw.get("cadence_s", self._cadence_s)))
                if isinstance(raw.get("cumulative"), Mapping):
                    for k in self._cumulative:
                        self._cumulative[k] = max(0, int(raw["cumulative"].get(k, 0) or 0))
                if isinstance(raw.get("cycles"), list):
                    self._cycles = [dict(c) for c in raw["cycles"] if isinstance(c, Mapping)][-self._max_cycles :]
            elif isinstance(raw, list):
                self._cycles = [dict(c) for c in raw if isinstance(c, Mapping)][-self._max_cycles :]
        except Exception:
            logger.warning("Failed loading Ouroboros cycles from %s", self._cycles_path, exc_info=True)

    def _persist(self) -> None:
        payload = {
            "enabled": self._enabled,
            "cadence_s": self._cadence_s,
            "cumulative": dict(self._cumulative),
            "cycles": self._cycles[-self._max_cycles :],
        }
        _write_json_atomic(self._cycles_path, payload)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="ouroboros", priority=priority)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def _resolve(self, direct: Any, state_attr: str) -> Any:
        if direct is not None:
            return direct
        if self._state is not None:
            return getattr(self._state, state_attr, None)
        return None

    def configure(self, *, enabled: bool | None = None, cadence_s: float | None = None) -> dict[str, Any]:
        if enabled is not None:
            self._enabled = bool(enabled)
        if cadence_s is not None:
            self._cadence_s = max(30.0, float(cadence_s))
        self._persist()
        self._wake_event.set()
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "running": self._running_cycle,
            "daemon_active": bool(self._task is not None and not self._task.done()),
            "cadence_s": self._cadence_s,
            "total_cycles": len(self._cycles),
            "last_cycle": self._cycles[-1] if self._cycles else None,
            "recent_cycles": list(reversed(self._cycles[-12:])),
            "cumulative": dict(self._cumulative),
        }

    async def run_cycle(
        self,
        *,
        trigger: str = "manual",
        workspace_path: str | None = None,
    ) -> dict[str, Any]:
        if self._running_cycle:
            return {"ok": False, "error": "An Ouroboros metabolism cycle is already running."}

        self._running_cycle = True
        cycle_id = f"ouro_{uuid.uuid4().hex[:8]}"
        started_at = time.time()
        t0 = time.monotonic()
        eff_ws = str(
            workspace_path
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        if not eff_ws:
            core_dir = self._repo_root / "core"
            if core_dir.is_dir():
                eff_ws = str(core_dir)
            elif self._repo_root.is_dir():
                eff_ws = str(self._repo_root)

        recall = self._resolve(self._recall_engine, "recall_engine")
        exp = self._resolve(self._experience_engine, "experience_engine")
        indexer = self._resolve(self._indexer, "indexer")
        evolver = self._resolve(self._prompt_evolver, "prompt_evolver")
        telemetry = self._resolve(self._telemetry_engine, "telemetry_engine")
        skills = self._resolve(self._skill_manager, "skill_manager")
        immune = self._resolve(self._immune_system, "immune_system")
        sentinel = self._resolve(self._sentinel, "sentinel")
        memory_store = self._resolve(self._memory_store, "memory_store") or self._resolve(None, "memory")
        tool_registry = self._resolve(self._tool_registry, "tool_registry")
        foresight_engine = self._resolve(self._foresight_engine, "foresight_engine")
        sim_arena = self._resolve(self._simulation_arena, "simulation_arena")

        phases: dict[str, dict[str, Any]] = {}
        facts_linked = 0
        domains_evolved: list[str] = []
        skills_synthesized: list[str] = []
        issues_healed = 0
        rolled_back_domains: list[str] = []

        try:
            # ---------------------------------------------------------------
            # Phase 1: Digest & Consolidate
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "digest", "status": "running", "trigger": trigger})
            p1_t0 = time.monotonic()
            indexed_files = 0
            try:
                if recall is not None and exp is not None and hasattr(recall, "summarize_activity"):
                    summary = await asyncio.to_thread(recall.summarize_activity, 24.0)
                    top_apps = summary.get("top_apps") or []
                    for app_item in top_apps[:5]:
                        app_name = str(app_item.get("app") or app_item.get("name") or "").strip() if isinstance(app_item, Mapping) else str(app_item).strip()
                        if app_name:
                            exp.upsert_entity(app_name, kind="tool", description="Recurring active desktop application")
                            exp.link_entities("User Workspace", "uses_app", app_name, source_kind="project", target_kind="tool", evidence="Ouroboros 24h recall digest")
                            facts_linked += 1
                    top_domains = summary.get("top_domains") or []
                    for dom_item in top_domains[:4]:
                        dom_name = str(dom_item.get("domain") or dom_item.get("name") or "").strip() if isinstance(dom_item, Mapping) else str(dom_item).strip()
                        if dom_name:
                            exp.upsert_entity(dom_name, kind="service", description="Frequently visited documentation/web domain")
                            exp.link_entities("User Workspace", "references", dom_name, source_kind="project", target_kind="service", evidence="Ouroboros 24h recall digest")
                            facts_linked += 1

                if exp is not None and hasattr(exp, "list_fixes"):
                    fixes = exp.list_fixes(limit=12)
                    for fx in fixes[:5]:
                        tool_nm = str(fx.get("tool_name") or "").strip()
                        ws_sc = str(fx.get("workspace_scope") or "global").strip()
                        if tool_nm:
                            exp.link_entities(ws_sc, "learned_fix_for", tool_nm, source_kind="project", target_kind="tool", evidence=str(fx.get("error_signature", ""))[:120])
                            facts_linked += 1

                if exp is not None and memory_store is not None and hasattr(memory_store, "list_rsi_runs"):
                    try:
                        merged_runs = await asyncio.to_thread(memory_store.list_rsi_runs, status="merged", limit=5)
                        for mr in merged_runs or []:
                            r_title = str(mr.get("title") or mr.get("slug") or "").strip()
                            if r_title:
                                exp.link_entities(
                                    "Kiri Core",
                                    "evolved_via_rsi",
                                    r_title[:80],
                                    source_kind="project",
                                    target_kind="upgrade",
                                    evidence=f"RSI #{mr.get('id')} merged",
                                )
                                facts_linked += 1
                    except Exception:
                        pass

                if indexer is not None and eff_ws and Path(eff_ws).is_dir():
                    if hasattr(indexer, "index_root_async"):
                        idx_res = await indexer.index_root_async(eff_ws, kind="workspace", bus=self._bus)
                    elif hasattr(indexer, "index_root"):
                        idx_res = await asyncio.to_thread(indexer.index_root, eff_ws, kind="workspace", bus=self._bus)
                    else:
                        idx_res = {}
                    if isinstance(idx_res, Mapping):
                        indexed_files = int(idx_res.get("indexed_files", 0) or 0)

                user_twin = self._resolve(None, "user_twin")
                twin_rules_upserted = 0
                if user_twin is not None and hasattr(user_twin, "distill_behavioral_profile"):
                    try:
                        tw_res = await user_twin.distill_behavioral_profile(
                            recall_engine=recall,
                            memory_store=memory_store,
                            steward_engine=self._resolve(None, "steward_engine"),
                        )
                        if isinstance(tw_res, Mapping):
                            twin_rules_upserted = int(tw_res.get("rules_upserted") or 0)
                    except Exception:
                        pass
                phases["digest"] = {
                    "status": "completed",
                    "facts_linked": facts_linked,
                    "indexed_files": indexed_files,
                    "twin_rules_upserted": twin_rules_upserted,
                    "duration_ms": int((time.monotonic() - p1_t0) * 1000),
                }
            except Exception as exc:
                phases["digest"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p1_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "digest", **phases["digest"]})

            # ---------------------------------------------------------------
            # Phase 2: Evolve & Optimize
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "evolve", "status": "running", "trigger": trigger})
            p2_t0 = time.monotonic()
            evolve_details: list[dict[str, Any]] = []
            try:
                if evolver is not None and hasattr(evolver, "evolve_domain"):
                    candidate_domains: list[str] = []
                    if exp is not None and hasattr(exp, "list_fixes"):
                        fixes_now = exp.list_fixes(limit=10)
                        if fixes_now:
                            candidate_domains.extend(["debugging", "coding"])
                    if telemetry is not None and hasattr(telemetry, "get_analytics"):
                        an = telemetry.get_analytics(hours=48.0)
                        for tk in (an.get("by_task_kind") or []):
                            d = str(tk.get("task_kind") or "").strip().lower()
                            if d in ("coding", "debugging", "research", "architecture") and d not in candidate_domains:
                                candidate_domains.append(d)
                    if not candidate_domains:
                        candidate_domains = ["general"]

                    for dom in dict.fromkeys(candidate_domains):
                        ev_res = await _maybe_await(
                            evolver.evolve_domain(
                                dom,
                                experience_engine=exp,
                                telemetry_engine=telemetry,
                                brain=self._brain,
                                bus=self._bus,
                            )
                        )
                        if isinstance(ev_res, Mapping):
                            promoted = bool(ev_res.get("promoted", False))
                            champ = ev_res.get("champion") if isinstance(ev_res.get("champion"), Mapping) else {}
                            fitness_val = ev_res.get("fitness")
                            if fitness_val is None:
                                fitness_val = champ.get("fitness_score")
                            evolve_details.append({"domain": dom, "promoted": promoted, "fitness": fitness_val})
                            if promoted:
                                domains_evolved.append(dom)
                phases["evolve"] = {
                    "status": "completed",
                    "domains_evolved": list(domains_evolved),
                    "details": evolve_details,
                    "duration_ms": int((time.monotonic() - p2_t0) * 1000),
                }
            except Exception as exc:
                phases["evolve"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p2_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "evolve", **phases["evolve"]})

            # ---------------------------------------------------------------
            # Phase 3: Skill & Playbook Synthesis
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "synthesize", "status": "running", "trigger": trigger})
            p3_t0 = time.monotonic()
            skipped_ephemeral = 0
            try:
                if exp is not None and skills is not None and hasattr(exp, "list_playbooks") and hasattr(skills, "create_skill"):
                    playbooks = exp.list_playbooks(limit=30)
                    for pb in playbooks:
                        succ = int(pb.get("success_count", 0) or 0)
                        if succ < 2:
                            continue
                        title = str(pb.get("title") or "").strip()
                        if not title:
                            continue
                        if _is_ephemeral_internal_playbook(title, str(pb.get("trigger_pattern") or "")):
                            skipped_ephemeral += 1
                            continue
                        slug = _slugify(f"sop-{title}")
                        if hasattr(skills, "read_skill") and skills.read_skill(slug) is not None:
                            continue
                        steps = pb.get("steps")
                        if not isinstance(steps, list):
                            try:
                                steps = json.loads(str(pb.get("steps_json") or "[]"))
                            except Exception:
                                steps = []
                        step_lines = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, start=1)) or "1. Follow learned sequence."
                        trig = str(pb.get("trigger_pattern") or title).strip()
                        triggers = [t.strip() for t in trig.split(",") if t.strip()][:5] or [title.lower()]
                        summary_txt = str(pb.get("summary") or f"Auto-synthesized SOP from {succ} successful runs.").strip()
                        instructions = (
                            f"# {title}\n\n"
                            f"{summary_txt}\n\n"
                            f"## Proven Steps (validated {succ}x)\n{step_lines}\n"
                        )
                        skills.create_skill(
                            name=title,
                            description=summary_txt[:200],
                            instructions=instructions,
                            triggers=triggers,
                            slug_override=slug,
                        )
                        skills_synthesized.append(slug)
                phases["synthesize"] = {
                    "status": "completed",
                    "skills_synthesized": list(skills_synthesized),
                    "skipped_ephemeral": skipped_ephemeral,
                    "duration_ms": int((time.monotonic() - p3_t0) * 1000),
                }
            except Exception as exc:
                phases["synthesize"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p3_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "synthesize", **phases["synthesize"]})

            # ---------------------------------------------------------------
            # Phase 4: Sentinel Verification & Auto-Heal
            # ---------------------------------------------------------------
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "heal_and_verify", "status": "running", "trigger": trigger})
            p4_t0 = time.monotonic()
            regression_detected = False
            sentinel_score: float | None = None
            heal_actions: list[str] = []
            try:
                if immune is not None and hasattr(immune, "auto_heal"):
                    heal_res = await _call_flexible(immune.auto_heal, brain=self._brain, bus=self._bus)
                    if isinstance(heal_res, Mapping):
                        issues_healed = int(heal_res.get("healed_count", 0) or 0)
                        raw_actions = heal_res.get("actions") or []
                        heal_actions = [
                            str(a.get("summary") or a.get("kind") or a) if isinstance(a, Mapping) else str(a)
                            for a in raw_actions
                        ]

                if sentinel is not None and hasattr(sentinel, "run_suite"):
                    sent_res = await _call_flexible(
                        sentinel.run_suite,
                        memory_store=memory_store,
                        indexer=indexer,
                        experience_engine=exp,
                        foresight_engine=foresight_engine,
                        prompt_evolver=evolver,
                        tool_registry=tool_registry,
                        immune_system=immune,
                        bus=self._bus,
                    )
                    if isinstance(sent_res, Mapping):
                        regression_detected = bool(sent_res.get("regression_detected", False))
                        raw_score = sent_res.get("score")
                        if raw_score is None:
                            raw_score = sent_res.get("overall_score")
                        if raw_score is not None:
                            sentinel_score = float(raw_score)
                        # Automatic safety rollback if newly promoted prompt caused regression!
                        if regression_detected and domains_evolved and evolver is not None and hasattr(evolver, "rollback_domain"):
                            for dom in domains_evolved:
                                rb_res = await _maybe_await(evolver.rollback_domain(dom))
                                if isinstance(rb_res, Mapping) and rb_res.get("ok", True):
                                    rolled_back_domains.append(dom)
                phases["heal_and_verify"] = {
                    "status": "completed",
                    "issues_healed": issues_healed,
                    "heal_actions": heal_actions,
                    "sentinel_score": sentinel_score,
                    "regression_detected": regression_detected,
                    "rolled_back_domains": list(rolled_back_domains),
                    "duration_ms": int((time.monotonic() - p4_t0) * 1000),
                }
            except Exception as exc:
                phases["heal_and_verify"] = {"status": "failed", "error": str(exc), "duration_ms": int((time.monotonic() - p4_t0) * 1000)}
            self._emit("ouroboros.cycle.progress", {"cycle_id": cycle_id, "phase": "heal_and_verify", **phases["heal_and_verify"]})

            # ---------------------------------------------------------------
            # Phase 5: Darwinian RSI Backlog Bridge (Evidence-Backed Only)
            # ---------------------------------------------------------------
            p5_t0 = time.monotonic()
            backlog_enqueued = 0
            try:
                if memory_store is not None and hasattr(memory_store, "upsert_rsi_backlog_item"):
                    import hashlib

                    arena_runs: list[Mapping[str, Any]] = []
                    if sim_arena is not None and hasattr(sim_arena, "list_runs"):
                        arena_runs = list(sim_arena.list_runs(limit=6) or [])
                    else:
                        arena_path = self._cycles_path.parent / "celestia_arena.json"
                        if arena_path.is_file():
                            try:
                                a_raw = json.loads(arena_path.read_text(encoding="utf-8"))
                                if isinstance(a_raw, Mapping) and isinstance(a_raw.get("runs"), list):
                                    arena_runs = [r for r in a_raw["runs"][-6:] if isinstance(r, Mapping)]
                                elif isinstance(a_raw, list):
                                    arena_runs = [r for r in a_raw[-6:] if isinstance(r, Mapping)]
                            except Exception:
                                pass

                    for ar in arena_runs:
                        verdict = str(ar.get("verdict") or "").upper()
                        probe_passed = ar.get("probe_passed")
                        if verdict == "VULNERABLE" or probe_passed is False:
                            tgt = str(ar.get("target") or "Kiri core module").strip()
                            vulns = ar.get("vulnerabilities") or []
                            v_txt = "; ".join(str(v)[:140] for v in vulns[:2]) if isinstance(vulns, list) else str(vulns)[:180]
                            fp = hashlib.sha256(f"arena:{tgt.lower()}".encode("utf-8")).hexdigest()[:24]
                            await asyncio.to_thread(
                                memory_store.upsert_rsi_backlog_item,
                                fingerprint=fp,
                                title=f"Harden Arena VULNERABLE target: {tgt[:100]}",
                                problem_statement=f"Red-Team Arena flagged '{tgt}' ({verdict}, probe_passed={probe_passed}): {v_txt or ar.get('summary_md', '')[:300]}",
                                source="arena_probe",
                                priority=8,
                                suggested_files=[tgt] if tgt.endswith(".py") else [],
                            )
                            backlog_enqueued += 1

                    if immune is not None and hasattr(immune, "get_status"):
                        im_now = immune.get_status() or {}
                        clusters = im_now.get("error_clusters") or []
                        if isinstance(clusters, Mapping):
                            clusters = list(clusters.values())
                        for cl in clusters[:3]:
                            if isinstance(cl, Mapping) and int(cl.get("count") or 0) >= 2:
                                sig = str(cl.get("signature") or "recurring fault").strip()
                                fp = hashlib.sha256(f"immune:{sig.lower()}".encode("utf-8")).hexdigest()[:24]
                                await asyncio.to_thread(
                                    memory_store.upsert_rsi_backlog_item,
                                    fingerprint=fp,
                                    title=f"Fix recurring immune fault ({cl.get('count')}x): {sig[:90]}",
                                    problem_statement=f"Immune system recorded {cl.get('count')} occurrences of fault cluster: {sig}",
                                    source="immune_cluster",
                                    priority=8,
                                    suggested_files=[],
                                )
                                backlog_enqueued += 1

                    if backlog_enqueued > 0 and hasattr(memory_store, "render_rsi_backlog_markdown"):
                        try:
                            await asyncio.to_thread(
                                memory_store.render_rsi_backlog_markdown,
                                self._cycles_path.parent / "rsi_backlog.md",
                            )
                        except Exception:
                            pass
                phases["darwinian_backlog_sync"] = {
                    "status": "completed",
                    "backlog_enqueued": backlog_enqueued,
                    "duration_ms": int((time.monotonic() - p5_t0) * 1000),
                }
            except Exception as exc:
                phases["darwinian_backlog_sync"] = {
                    "status": "failed",
                    "error": str(exc),
                    "duration_ms": int((time.monotonic() - p5_t0) * 1000),
                }

            self._cumulative["facts_linked"] += facts_linked
            self._cumulative["domains_evolved"] += len(domains_evolved)
            self._cumulative["skills_synthesized"] += len(skills_synthesized)
            self._cumulative["issues_healed"] += issues_healed
            self._cumulative["rollbacks_triggered"] += len(rolled_back_domains)

            cycle_record = {
                "ok": all(p.get("status") == "completed" for p in phases.values()),
                "cycle_id": cycle_id,
                "trigger": str(trigger or "manual"),
                "workspace_path": eff_ws,
                "phases": phases,
                "facts_linked": facts_linked,
                "domains_evolved": domains_evolved,
                "skills_synthesized": skills_synthesized,
                "issues_healed": issues_healed,
                "rolled_back_domains": rolled_back_domains,
                "regression_detected": regression_detected,
                "sentinel_score": sentinel_score,
                "started_at": started_at,
                "finished_at": time.time(),
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
            self._cycles.append(cycle_record)
            self._cycles = self._cycles[-self._max_cycles :]
            self._persist()
            self._emit("ouroboros.cycle.finished", cycle_record, priority=Priority.HIGH)

            # v11 Heavenly Principles homeostasis drift & event-triggered auto-conclave (non-fatal)
            hp_eng = self._resolve(None, "heavenly_principles")
            if hp_eng is not None and hasattr(hp_eng, "apply_ouroboros_homeostasis"):
                try:
                    hp_eng.apply_ouroboros_homeostasis()
                except Exception:
                    logger.debug("Ouroboros Shade homeostasis skipped", exc_info=True)
            conclave_eng = self._resolve(None, "shade_conclave")
            if (
                conclave_eng is not None
                and hasattr(conclave_eng, "maybe_trigger_auto_conclave")
                and (regression_detected or rolled_back_domains or skills_synthesized or issues_healed > 0)
            ):
                try:
                    ev_summary = (
                        f"Cycle {cycle_id}: healed={issues_healed}, skills={len(skills_synthesized)}, "
                        f"regression={regression_detected}, score={sentinel_score}"
                    )
                    await _call_flexible(
                        conclave_eng.maybe_trigger_auto_conclave,
                        event_kind="ouroboros_cycle",
                        summary=ev_summary,
                        caller_id="time",
                        invitee_ids=("reason", "death" if (regression_detected or issues_healed > 0) else "life"),
                        brain=self._brain,
                        registry=tool_registry,
                        auto_approve=True,
                    )
                except Exception:
                    logger.debug("Ouroboros auto-conclave skipped", exc_info=True)
            return cycle_record
        finally:
            self._running_cycle = False

    async def _daemon_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._cadence_s)
            except TimeoutError:
                if self._enabled and not self._stop_event.is_set():
                    try:
                        await self.run_cycle(trigger="scheduled")
                    except Exception:
                        logger.warning("Scheduled Ouroboros cycle failed", exc_info=True)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._daemon_loop(), name="ouroboros:metabolism")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def register_ouroboros_tools(registry: ToolRegistry, engine: OuroborosEngine | None = None) -> None:
    """Register `ouroboros_status` (`READ_ONLY`) and `ouroboros_run_cycle` (`SAFE_WRITE`) on `ToolRegistry`."""

    def _resolve(ctx: ToolContext) -> OuroborosEngine | None:
        if engine is not None:
            return engine
        if ctx.state is not None:
            cand = getattr(ctx.state, "ouroboros_engine", None)
            if isinstance(cand, OuroborosEngine):
                return cand
        return None

    async def _handle_status(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "OuroborosEngine unavailable."}), summary="ouroboros unavailable")
        st = eng.get_status()
        return ToolResult(
            ok=True,
            output=json.dumps({"ok": True, "status": st}, ensure_ascii=False),
            summary=f"ouroboros cycles={st['total_cycles']} enabled={st['enabled']}",
        )

    async def _handle_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        eng = _resolve(ctx)
        if eng is None:
            return ToolResult(ok=False, output=json.dumps({"ok": False, "error": "OuroborosEngine unavailable."}), summary="ouroboros unavailable")
        ws = str(args.get("workspace_path") or ctx.active_workspace_path or "").strip() or None
        trig = str(args.get("trigger") or "manual").strip() or "manual"
        res = await eng.run_cycle(trigger=trig, workspace_path=ws)
        return ToolResult(
            ok=bool(res.get("ok")),
            output=json.dumps(res, ensure_ascii=False),
            summary=f"ouroboros {res.get('cycle_id', '')}: linked={res.get('facts_linked', 0)}, skills={len(res.get('skills_synthesized', []))}",
        )

    registry.register(
        ToolSpec(
            name="ouroboros_status",
            description="Inspect Kiri's closed-loop Ouroboros self-sustaining metabolism status, cumulative evolution counters, and recent cycles.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            handler=_handle_status,
            source="builtin",
            worker_allowed=True,
        )
    )

    registry.register(
        ToolSpec(
            name="ouroboros_run_cycle",
            description=(
                "Trigger Kiri's 4-phase Ouroboros self-sustaining metabolism cycle immediately: "
                "(1) Digest & consolidate recall/fixes into knowledge graph, (2) Evolve prompt champions, "
                "(3) Synthesize reusable SKILL.md SOPs from proven playbooks, (4) Auto-heal & Sentinel regression verify."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "trigger": {"type": "string", "description": "Trigger label (manual|idle|scheduled)."},
                    "workspace_path": {"type": "string", "description": "Optional workspace path for incremental RAG indexing."},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            handler=_handle_run,
            source="builtin",
            worker_allowed=True,
        )
    )
