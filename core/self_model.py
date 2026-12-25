from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any, Final

from core.tools.mcp_client import parse_mcp_servers
from core.tools.registry import ToolRegistry, ToolTier

_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]+")
_SLASH_SHORTCUTS: Final[tuple[str, ...]] = (
    "/projects",
    "/project cancel <run_id>",
    "/decree <goal>",
    "/throne",
    "/conclave",
    "/parliament",
    "/rsi status",
    "/rsi diff <run_id>",
    "/merge rsi <run_id>",
    "/reject rsi <run_id>",
    "/jobs",
    "/workspaces",
    "/workspace <alias>",
    "/mcp refresh",
    "/privacy on",
    "/privacy off",
)


def _clean_short_desc(raw: Any, *, max_len: int = 120) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(raw or "")).split()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _configured_workspace_aliases(cfg: Mapping[str, Any]) -> list[str]:
    agent_cfg = cfg.get("agent", {})
    ws_cfg = agent_cfg.get("workspaces", {}) if isinstance(agent_cfg, Mapping) else {}
    if not isinstance(ws_cfg, Mapping):
        return []
    return sorted(
        str(k).strip().lower()
        for k, v in ws_cfg.items()
        if str(k).strip().lower() not in ("", "default_workspace", "log_globs")
        and v is not None
        and str(v).strip()
    )


def _configured_pc_roots(cfg: Mapping[str, Any]) -> list[str]:
    agent_cfg = cfg.get("agent", {})
    roots_cfg = agent_cfg.get("pc_roots", {}) if isinstance(agent_cfg, Mapping) else {}
    if not isinstance(roots_cfg, Mapping):
        return []
    return sorted(
        str(k).strip().lower()
        for k, v in roots_cfg.items()
        if str(k).strip() and v is not None and str(v).strip()
    )


def _collect_active_senses(loaded_plugins: Mapping[str, Any] | Iterable[str] | None) -> list[str]:
    if loaded_plugins is None:
        return []
    keys = loaded_plugins.keys() if isinstance(loaded_plugins, Mapping) else loaded_plugins
    names: set[str] = set()
    for raw_key in keys:
        key = str(raw_key).strip()
        if key.startswith("sense."):
            names.add(key[6:])
        elif key.startswith("rule.") and key != "rule.brain_chat":
            names.add(key[5:])
    return sorted(names)


def build_static_capability_manifest(
    registry: ToolRegistry | None,
    config: Mapping[str, Any] | None,
    loaded_plugins: Mapping[str, Any] | Iterable[str] | None = None,
) -> str:
    """Build a crisp (~90-token) high-level capability summary for the system prompt."""
    del loaded_plugins
    cfg = config if isinstance(config, Mapping) else {}
    ws_aliases = _configured_workspace_aliases(cfg)
    ws_label = f" ({', '.join(ws_aliases)})" if ws_aliases else ""
    mcp_names = sorted(s.name for s in parse_mcp_servers(cfg))
    mcp_label = f"; MCP: {', '.join(mcp_names)}" if mcp_names else ""
    tool_count = len(registry.list_specs(include_blocked=False)) if registry is not None else 0
    tool_note = f"{tool_count} active tools" if tool_count else "full desktop toolset"

    return (
        "[CAPABILITIES]\n"
        f"- Agency ({tool_note}): IDE/FS/Git/Shell/Python, Canvas, Checkpoints, UIA Computer-Use, Browser, Remote{ws_label}{mcp_label}.\n"
        "- Cognition: Hybrid Memory, @codebase RAG, Recall, Experience Graph, Celestia ToT/Council/Arena, Research, Foresight, Prompt Evolver.\n"
        "- Autonomy & Ouroboros: Teams, Workflows, Planner, Missions, App Studio, Tool Forge, Projects/RSI, Immune Self-Heal, Governor, Sentinel, Heavenly Principles & 6 Shades (incl. Gremory of Economy & Celestia Parliament), Soft-Cap Token Optimizer, Autonomous Steward. Call `self_inspect` for live status."
    )


def build_capabilities_catalog(
    registry: ToolRegistry | None,
    config: Mapping[str, Any] | None,
    loaded_plugins: Mapping[str, Any] | Iterable[str] | None,
    *,
    projects_info: Mapping[str, Any] | None = None,
    pc_info: Mapping[str, Any] | None = None,
    mcp_info: Mapping[str, Any] | None = None,
    worker_info: Mapping[str, Any] | None = None,
    rsi_info: Mapping[str, Any] | None = None,
    workspaces_info: Mapping[str, Any] | None = None,
    state_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured live capabilities catalog for `self_inspect(section='capabilities')`."""
    cfg = config if isinstance(config, Mapping) else {}

    def _has_any_tool(*names: str) -> bool:
        if registry is None:
            return True
        return any(registry.get(n) is not None for n in names)

    memory_cfg = cfg.get("memory", {})
    memory_enabled = bool(memory_cfg.get("enabled", True)) if isinstance(memory_cfg, Mapping) else True

    vision_cfg = cfg.get("vision", {})
    peek_cfg = bool(vision_cfg.get("allow_assistant_peek", True)) if isinstance(vision_cfg, Mapping) else True
    peek_live = bool(state_info.get("allow_assistant_peek", peek_cfg)) if isinstance(state_info, Mapping) else peek_cfg
    peek_reg = _has_any_tool("screen_capture", "screen_peek", "vision_capture")
    vision_ready = bool(peek_reg and peek_live)

    ws_aliases = (
        list(workspaces_info.get("aliases") or [])
        if isinstance(workspaces_info, Mapping) and workspaces_info.get("aliases")
        else _configured_workspace_aliases(cfg)
    )

    if isinstance(pc_info, Mapping):
        pc_roots = sorted(str(a) for a in (pc_info.get("configured_pc_roots") or ()))
        pc_installed = bool(pc_info.get("installed", True))
        pc_status = str(pc_info.get("status", "ready"))
    else:
        pc_roots = _configured_pc_roots(cfg)
        pc_installed = _has_any_tool("pc_usage_summary", "fs_list", "fs_read")
        pc_status = "ready" if pc_installed else "disabled"

    if isinstance(projects_info, Mapping):
        proj_installed = bool(projects_info.get("installed", False) and projects_info.get("enabled", True))
        proj_configured = bool(projects_info.get("configured", False))
        proj_status = str(projects_info.get("status", "disabled") or "disabled")
        proj_roots = sorted(str(a) for a in (projects_info.get("configured_roots") or ()))
        proj_auto = bool(projects_info.get("allow_auto_mode", True))
    else:
        from core.projects.config import ProjectsConfig

        raw_proj_cfg = cfg.get("projects", {})
        proj_enabled = bool(raw_proj_cfg.get("enabled", True)) if isinstance(raw_proj_cfg, Mapping) else True
        proj_reg = _has_any_tool("project_run", "project_list_roots", "project_run_task")
        proj_installed = bool(proj_enabled and proj_reg)
        p_cfg = ProjectsConfig.from_global_config(cfg)
        proj_roots = sorted(p_cfg.roots.keys())
        proj_configured = bool(proj_roots) or proj_installed
        proj_auto = bool(p_cfg.allow_auto_mode)
        proj_status = "ready" if proj_installed else "disabled"

    raw_rsi = rsi_info if isinstance(rsi_info, Mapping) else cfg.get("rsi", {})
    rsi_enabled = bool(raw_rsi.get("enabled", True)) if isinstance(raw_rsi, Mapping) else True
    rsi_reg = _has_any_tool("rsi_run", "rsi_list_runs", "rsi_start_upgrade")
    rsi_ready = bool(rsi_enabled and rsi_reg)

    raw_wrk = worker_info if isinstance(worker_info, Mapping) else cfg.get("worker", {})
    worker_enabled = bool(raw_wrk.get("enabled", True)) if isinstance(raw_wrk, Mapping) else True
    worker_reg = _has_any_tool("queue_job", "task_run_background")
    worker_ready = bool(worker_enabled and worker_reg)

    if isinstance(mcp_info, Mapping):
        mcp_names = sorted(str(s.get("name", "")) for s in (mcp_info.get("servers") or ()) if s.get("name"))
    else:
        mcp_names = sorted(s.name for s in parse_mcp_servers(cfg))
    mcp_configured = bool(mcp_names)

    active_senses = _collect_active_senses(loaded_plugins)

    subsystems: dict[str, dict[str, Any]] = {
        "memory_and_continuity": {
            "status": "ready" if memory_enabled else "disabled",
            "installed": True,
            "configured": memory_enabled,
            "summary": "Hybrid sqlite-vec + FTS5 BM25 RRF memory, unified threads, open loops, and episodic diary."
            if memory_enabled else "Persistence disabled.",
        },
        "vision_screen_peek": {
            "status": "ready" if vision_ready else "disabled",
            "installed": peek_reg,
            "configured": peek_live,
            "summary": "On-demand high-clarity screen/window capture, Set-of-Mark UIA overlay, and local WinRT OCR."
            if vision_ready else "Vision capture disabled.",
        },
        "dev_copilot": {
            "status": "ready",
            "installed": True,
            "configured": True,
            "summary": f"Full-disk FS/code/git/shell/python_exec/artifact_publish tools; workspaces: {', '.join(ws_aliases) or 'default'}.",
        },
        "pc_awareness": {
            "status": pc_status,
            "installed": pc_installed,
            "configured": True,
            "summary": f"App usage tracking and full filesystem access{f' (aliases: {', '.join(pc_roots)})' if pc_roots else ''}.",
        },
        "projects_agy": {
            "status": proj_status,
            "installed": proj_installed,
            "configured": proj_configured,
            "summary": f"Parallel git-worktree coding delegation (roots: {', '.join(proj_roots) or 'direct paths'}; auto_mode={proj_auto})."
            if proj_installed else "Projects disabled.",
        },
        "rsi_self_improvement": {
            "status": "ready" if rsi_ready else "disabled",
            "installed": rsi_reg,
            "configured": rsi_enabled,
            "summary": "Isolated git-worktree self-upgrades, verification, and LocalMergeQueue hot-swap."
            if rsi_ready else "RSI disabled.",
        },
        "async_worker": {
            "status": "ready" if worker_ready else "disabled",
            "installed": worker_reg,
            "configured": worker_enabled,
            "summary": "Concurrent background worker lanes and scheduled automations." if worker_ready else "Worker disabled.",
        },
        "mcp_servers": {
            "status": "ready" if mcp_configured else "installed_unconfigured",
            "installed": True,
            "configured": mcp_configured,
            "summary": f"MCP servers: {', '.join(mcp_names)}." if mcp_configured else "MCP client ready (0 servers configured).",
        },
        "senses_and_rules": {
            "status": "ready" if active_senses else "installed_unconfigured",
            "installed": True,
            "configured": bool(active_senses),
            "summary": f"Active plugins: {', '.join(active_senses)}." if active_senses else "No sense/rule plugins loaded.",
        },
        "knowledge_rag": {
            "status": "ready" if _has_any_tool("knowledge_search", "knowledge_manage") else "installed_unconfigured",
            "installed": _has_any_tool("knowledge_search", "knowledge_manage"),
            "configured": _has_any_tool("knowledge_search", "knowledge_manage"),
            "summary": "Hybrid semantic + FTS5 RAG index for @codebase and @docs (`knowledge_search`, `knowledge_manage`).",
        },
        "multi_agent_teams": {
            "status": "ready" if _has_any_tool("team_run", "team_inspect") else "installed_unconfigured",
            "installed": _has_any_tool("team_run", "team_inspect"),
            "configured": _has_any_tool("team_run", "team_inspect"),
            "summary": "Multi-agent specialist teams with parallel role orchestration (`team_run`, `team_inspect`).",
        },
        "visual_workflows": {
            "status": "ready" if _has_any_tool("workflow_manage") else "installed_unconfigured",
            "installed": _has_any_tool("workflow_manage"),
            "configured": _has_any_tool("workflow_manage"),
            "summary": "Persistent visual DAG automation pipelines with live run tracing (`workflow_manage`).",
        },
        "deep_research": {
            "status": "ready" if _has_any_tool("deep_research") else "installed_unconfigured",
            "installed": _has_any_tool("deep_research"),
            "configured": _has_any_tool("deep_research"),
            "summary": "Multi-source web research synthesis with inline citations and Canvas export (`deep_research`).",
        },
        "computer_use": {
            "status": "ready" if _has_any_tool("desktop_agent_run", "gui_act") else "installed_unconfigured",
            "installed": _has_any_tool("desktop_agent_run", "gui_act"),
            "configured": _has_any_tool("desktop_agent_run", "gui_act"),
            "summary": "Closed-loop Set-of-Mark UIA + vision + SendInput desktop automation (`desktop_agent_run`, `gui_inspect`, `gui_act`).",
        },
        "tool_forge": {
            "status": "ready" if _has_any_tool("forge_tool", "forge_manage") else "installed_unconfigured",
            "installed": _has_any_tool("forge_tool", "forge_manage"),
            "configured": _has_any_tool("forge_tool", "forge_manage"),
            "summary": "Runtime Tool Forge to author, sandbox-test, persist, and hot-load permanent Python tools (`forge_tool`, `forge_manage`).",
        },
        "experience_graph": {
            "status": "ready" if _has_any_tool("experience_query", "experience_record") else "installed_unconfigured",
            "installed": _has_any_tool("experience_query", "experience_record"),
            "configured": _has_any_tool("experience_query", "experience_record"),
            "summary": "Self-learning Knowledge Graph of entities, relations, learned error fixes, and reusable SOP playbooks (`experience_query`, `experience_record`).",
        },
        "autonomous_missions": {
            "status": "ready" if _has_any_tool("mission_manage") else "installed_unconfigured",
            "installed": _has_any_tool("mission_manage"),
            "configured": _has_any_tool("mission_manage"),
            "summary": "Autonomous Missions OS for scheduled/continuous multi-step goals with run telemetry (`mission_manage`).",
        },
        "cognitive_council": {
            "status": "ready" if _has_any_tool("council_deliberate") else "installed_unconfigured",
            "installed": _has_any_tool("council_deliberate"),
            "configured": _has_any_tool("council_deliberate"),
            "summary": "3-seat Multi-Model Cognitive Council (Architect, Skeptic, Pragmatist) with consensus synthesis (`council_deliberate`).",
        },
        "workspace_checkpoints": {
            "status": "ready" if _has_any_tool("checkpoint_manage") else "installed_unconfigured",
            "installed": _has_any_tool("checkpoint_manage"),
            "configured": _has_any_tool("checkpoint_manage"),
            "summary": "Instant time-travel workspace snapshots and one-click rollback (`checkpoint_manage`).",
        },
        "photographic_recall": {
            "status": "ready" if _has_any_tool("recall_search", "recall_timeline", "recall_clipboard") else "installed_unconfigured",
            "installed": _has_any_tool("recall_search", "recall_timeline", "recall_clipboard"),
            "configured": _has_any_tool("recall_search", "recall_timeline", "recall_clipboard"),
            "summary": "Local temporal activity timeline, window/browser/OCR recall, and clipboard history (`recall_search`, `recall_timeline`, `recall_clipboard`).",
        },
        "app_studio": {
            "status": "ready" if _has_any_tool("app_studio_publish", "app_studio_manage") else "installed_unconfigured",
            "installed": _has_any_tool("app_studio_publish", "app_studio_manage"),
            "configured": _has_any_tool("app_studio_publish", "app_studio_manage"),
            "summary": "Generative App Studio publishing persistent interactive HTML/JS mini-apps (`app_studio_publish`, `app_studio_manage`).",
        },
        "goal_planner": {
            "status": "ready" if _has_any_tool("goal_plan_create", "goal_plan_manage") else "installed_unconfigured",
            "installed": _has_any_tool("goal_plan_create", "goal_plan_manage"),
            "configured": _has_any_tool("goal_plan_create", "goal_plan_manage"),
            "summary": "Hierarchical DAG Goal Planner decomposing large objectives into executable milestones (`goal_plan_create`, `goal_plan_manage`).",
        },
        "routing_telemetry": {
            "status": "ready" if _has_any_tool("routing_analytics") else "installed_unconfigured",
            "installed": _has_any_tool("routing_analytics"),
            "configured": _has_any_tool("routing_analytics"),
            "summary": "Adaptive provider/model latency, cost, and win-rate telemetry (`routing_analytics`).",
        },
        "remote_bridge": {
            "status": "ready" if _has_any_tool("remote_notify", "remote_status") else "installed_unconfigured",
            "installed": _has_any_tool("remote_notify", "remote_status"),
            "configured": _has_any_tool("remote_notify", "remote_status"),
            "summary": "Mobile /mobile PWA, Telegram, and Discord remote control & notifications (`remote_notify`, `remote_status`).",
        },
        "celestia_reasoning": {
            "status": "ready" if _has_any_tool("celestia_reason", "arena_stress_test") else "installed_unconfigured",
            "installed": _has_any_tool("celestia_reason", "arena_stress_test"),
            "configured": _has_any_tool("celestia_reason", "arena_stress_test"),
            "summary": "Tree-of-Thought Best-of-N verified reasoning and Red/Blue Adversarial Verification Arena (`celestia_reason`, `arena_stress_test`).",
        },
        "neural_foresight": {
            "status": "ready" if _has_any_tool("foresight_predict", "foresight_feedback") else "installed_unconfigured",
            "installed": _has_any_tool("foresight_predict", "foresight_feedback"),
            "configured": _has_any_tool("foresight_predict", "foresight_feedback"),
            "summary": "Proactive next-action & context prediction engine with feedback learning (`foresight_predict`, `foresight_feedback`).",
        },
        "prompt_evolver": {
            "status": "ready" if _has_any_tool("evolver_status", "evolver_run") else "installed_unconfigured",
            "installed": _has_any_tool("evolver_status", "evolver_run"),
            "configured": _has_any_tool("evolver_status", "evolver_run"),
            "summary": "Self-optimizing evolutionary prompt genome lab with champion tracking & rollback (`evolver_status`, `evolver_run`).",
        },
        "ouroboros_vitality": {
            "status": "ready" if _has_any_tool("ouroboros_status", "immune_status", "governor_status", "sentinel_run") else "installed_unconfigured",
            "installed": _has_any_tool("ouroboros_status", "immune_status", "governor_status", "sentinel_run"),
            "configured": _has_any_tool("ouroboros_status", "immune_status", "governor_status", "sentinel_run"),
            "summary": "Self-sustaining Immune System, 4-phase Ouroboros metabolism daemon, Compute Governor survival shield, and 6-probe Capability Sentinel (`ouroboros_*`, `immune_*`, `governor_*`, `sentinel_*`).",
        },
        "heavenly_principles_shades": {
            "status": "ready" if _has_any_tool("shade_invoke", "sovereign_decree", "heavenly_tribunal", "shade_meeting") else "installed_unconfigured",
            "installed": _has_any_tool("shade_invoke", "sovereign_decree", "heavenly_tribunal", "shade_meeting"),
            "configured": _has_any_tool("shade_invoke", "sovereign_decree", "heavenly_tribunal", "shade_meeting"),
            "summary": "The Heavenly Principles & Six Living Shades (Logos, Asmoday, Istaroth, Naberius, Ronova, and Gremory of Economy) with scoped authorities, Soft-Cap Token Stewardship (`economy_ledger`, `request_token_bypass`, `judge_token_bypass`), Tribunal, Redemption Trials, Conclaves, Accords & `/decree` routing.",
        },
        "token_optimizer": {
            "status": "ready" if _has_any_tool("tool_expand") else "installed_unconfigured",
            "installed": _has_any_tool("tool_expand"),
            "configured": True,
            "summary": "Precision-guarded 0ms 4-tier complexity routing (`nano`/`fast`/`agent`/`deep`), cache-friendly domain packs with `tool_expand`, and traceback-preserving output folding.",
        },
        "autonomous_steward": {
            "status": "ready" if _has_any_tool("steward_status", "steward_run_sweep") else "installed_unconfigured",
            "installed": _has_any_tool("steward_status", "steward_run_sweep"),
            "configured": True,
            "summary": "Unprompted System & Human Stewardship daemon on isolated NVIDIA Key-2 (`steward_status`, `steward_run_sweep`, `steward_act`): Shadow Patch Furnace (`pytest` tournament), 120B VL Visual Struggle Guard, dirty-repo crash insurance, downloads quarantine & Undo, and Morning Handover.",
        },
        "user_twin": {
            "status": "ready" if _has_any_tool("user_twin_status", "user_twin_manage") else "installed_unconfigured",
            "installed": _has_any_tool("user_twin_status", "user_twin_manage"),
            "configured": True,
            "summary": "Counterfactual User Twin (`user_twin_status`, `user_twin_manage`) distilling implicit coding taste & workflow invariants from post-turn rewrites and corrections with Ronova anti-sycophancy veto and Bayesian survival feedback.",
        },
    }

    tool_groups: dict[str, list[dict[str, Any]]] = {}
    if registry is not None:
        for sp in registry.list_specs(include_blocked=False):
            if getattr(sp, "hidden_from_llm", False):
                continue
            src = str(sp.source or "builtin").strip() or "builtin"
            tool_groups.setdefault(src, []).append(
                {
                    "name": sp.name,
                    "tier": sp.tier.value,
                    "dynamic_tier": sp.tier_resolver is not None,
                    "summary": _clean_short_desc(sp.description, max_len=110),
                }
            )

    return {
        "subsystems": subsystems,
        "tool_groups": {src: tool_groups[src] for src in sorted(tool_groups.keys())},
        "chat_shortcuts": list(_SLASH_SHORTCUTS),
    }


def build_affective_self_digest(
    *,
    state: Any = None,
    memory: Any = None,
    diary_limit: int = 5,
    loop_limit: int = 8,
) -> dict[str, Any]:
    """Build a concise continuity digest (beliefs, recent diary entries, active open loops, mood summary)."""
    from core.affect import KiriAffectEngine

    aff_eng: KiriAffectEngine | None = None
    if state is not None and isinstance(getattr(state, "affect_engine", None), KiriAffectEngine):
        aff_eng = state.affect_engine
    elif memory is not None and hasattr(memory, "load_affect_state"):
        try:
            row = memory.load_affect_state()
            if isinstance(row, Mapping):
                aff_eng = KiriAffectEngine.from_db_dict(row)
        except Exception:
            aff_eng = None

    beliefs = [
        _clean_short_desc(b, max_len=220)
        for b in (aff_eng.autobiographical_beliefs[-12:] if aff_eng is not None else ())
        if _clean_short_desc(b, max_len=220)
    ]

    recent_diary: list[dict[str, Any]] = []
    if memory is not None and diary_limit > 0 and hasattr(memory, "list_episodic_diary"):
        try:
            for entry in memory.list_episodic_diary(limit=max(1, min(14, int(diary_limit)))):
                if isinstance(entry, Mapping) and _clean_short_desc(entry.get("entry_text", ""), max_len=480):
                    recent_diary.append(
                        {
                            "diary_date": str(entry.get("diary_date", "") or "").strip(),
                            "entry_text": _clean_short_desc(entry.get("entry_text", ""), max_len=480),
                            "highlights": [
                                _clean_short_desc(h, max_len=140)
                                for h in (entry.get("highlights") or ())
                                if _clean_short_desc(h, max_len=140)
                            ][:4],
                        }
                    )
        except Exception:
            recent_diary = []

    active_loops: list[dict[str, Any]] = []
    if memory is not None and loop_limit > 0 and hasattr(memory, "list_open_loops"):
        try:
            for lp in memory.list_open_loops(statuses=("open", "surfaced"), limit=max(1, min(25, int(loop_limit)))):
                if isinstance(lp, Mapping) and _clean_short_desc(lp.get("topic", ""), max_len=120):
                    active_loops.append(
                        {
                            "id": int(lp.get("id", 0) or 0),
                            "topic": _clean_short_desc(lp.get("topic", ""), max_len=120),
                            "context_summary": _clean_short_desc(lp.get("context_summary", ""), max_len=200),
                            "priority": int(lp.get("priority", 5) or 5),
                        }
                    )
        except Exception:
            active_loops = []

    return {
        "autobiographical_beliefs": beliefs,
        "recent_diary": recent_diary,
        "active_open_loops": active_loops,
        "relational_baseline": {"affect_summary": aff_eng.affect_summary()} if aff_eng is not None else {},
    }
