from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any, Final

from core.tools.mcp_client import parse_mcp_servers
from core.tools.pc_awareness import PCJail
from core.tools.registry import ToolRegistry, ToolTier

_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]+")
_DOTENV_RE: Final[re.Pattern[str]] = re.compile(r"\.env\b", flags=re.IGNORECASE)

_SENSE_LABELS: Final[dict[str, str]] = {
    "win32_window": "win32_window (Win32 foreground window hooks)",
    "fullscreen_guard": "fullscreen_guard (fullscreen pause guard)",
    "idle_hook": "idle_hook (idle/resume tracker)",
    "media_sense": "media_sense (Windows SMTC media)",
    "browser_bridge": "browser_bridge (Chrome MV3 study bridge)",
    "battery_sense": "battery_sense (battery/AC monitor)",
    "system_load": "system_load (high CPU/RAM monitor)",
    "external_webhook": "external_webhook (loopback webhook bridge)",
}

_RULE_LABELS: Final[dict[str, str]] = {
    "ambient_senses": "ambient_senses (ambient triggers)",
    "app_usage_tracker": "app_usage_tracker (title-free daily app usage)",
    "auto_focus": "auto_focus (auto-focus detector)",
    "debug_spiral": "debug_spiral (debug thrash detector)",
    "distraction_drift": "distraction_drift (focus drift nudges)",
    "episodic_recall": "episodic_recall (episodic recall)",
    "idle_return": "idle_return (idle/break return check-ins)",
    "inner_life": "inner_life (circadian props & 5-axis state)",
    "late_night": "late_night (late-night sleepy cadence)",
    "memory_recorder": "memory_recorder (session & strike recorder)",
    "post_fullscreen": "post_fullscreen (post-fullscreen debrief)",
    "sensory_choreographer": "sensory_choreographer (pose/prop/lighting arbiter)",
    "stuck_vs_dodging": "stuck_vs_dodging (stuck-vs-dodging classifier)",
    "study_copilot": "study_copilot (study copilot)",
}
_PERCEPTION_RULE_LABELS = _RULE_LABELS

_CHAT_SHORTCUTS: Final[tuple[str, ...]] = (
    "/projects",
    "/project cancel <run_id>",
    "/rsi status",
    "/rsi diff <run_id>",
    "/merge rsi <run_id>",
    "/reject rsi <run_id>",
    "/jobs",
    "show job #<id>",
    "run job #<id> now",
    "/workspaces",
    "/workspace <alias>",
    "/mcp refresh",
    "/privacy on",
    "/privacy off",
    "/peek on",
    "/peek off",
    "focus: <goal>",
    "done",
    "cancel focus",
    "remember: <fact>",
    "no snark",
    "snark on",
)


def _clean_short_desc(raw: Any, *, max_len: int = 110) -> str:
    cleaned = " ".join(_CTRL_RE.sub(" ", str(raw or "")).split()).strip()
    if not cleaned:
        return ""
    cleaned = _DOTENV_RE.sub("secret files", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _extract_plugin_short_desc(entry: Any, *, max_len: int = 48) -> str:
    spec = getattr(entry, "spec", None)
    raw_desc = getattr(spec, "description", "") if spec is not None else ""
    cleaned = _clean_short_desc(raw_desc, max_len=max_len)
    if not cleaned:
        return ""
    if ":\\" in cleaned or ":/" in cleaned or "\\" in cleaned:
        return ""
    return cleaned


def _collect_active_senses(loaded_plugins: Mapping[str, Any] | Iterable[str] | None) -> list[str]:
    if loaded_plugins is None:
        return []
    is_mapping = isinstance(loaded_plugins, Mapping)
    keys = loaded_plugins.keys() if is_mapping else loaded_plugins
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_key in keys:
        key = str(raw_key).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        entry = loaded_plugins.get(raw_key) if is_mapping else None
        if key.startswith("sense."):
            name = key[6:]
            label = _SENSE_LABELS.get(name)
            if label is None:
                short_desc = _extract_plugin_short_desc(entry, max_len=48)
                label = f"{name} ({short_desc})" if short_desc else name
            items.append((key, label))
        elif key.startswith("rule."):
            name = key[5:]
            if name == "brain_chat":
                continue
            label = _RULE_LABELS.get(name)
            if label is None:
                short_desc = _extract_plugin_short_desc(entry, max_len=48)
                label = f"{name} ({short_desc})" if short_desc else name
            items.append((key, label))
    items.sort(key=lambda pair: pair[0])
    return [label for _, label in items]


def _format_workspaces_line(cfg: Mapping[str, Any]) -> str:
    agent_cfg = cfg.get("agent", {})
    if not isinstance(agent_cfg, Mapping):
        return "- Workspaces: none configured."
    ws_cfg = agent_cfg.get("workspaces", {})
    if not isinstance(ws_cfg, Mapping):
        return "- Workspaces: none configured."

    default_alias = str(ws_cfg.get("default_workspace", "") or "").strip().lower()
    aliases: set[str] = set()
    for raw_key, raw_val in ws_cfg.items():
        alias = str(raw_key).strip().lower()
        if not alias or alias in ("default_workspace", "log_globs"):
            continue
        if isinstance(raw_val, str) and raw_val.strip():
            aliases.add(alias)
        elif raw_val is not None and str(raw_val).strip():
            aliases.add(alias)

    if not aliases:
        return "- Workspaces: none configured."

    formatted = [
        f"{alias} (default)" if default_alias and alias == default_alias else alias
        for alias in sorted(aliases)
    ]
    return f"- Workspaces: {', '.join(formatted)}."


def _format_pc_awareness_clause(cfg: Mapping[str, Any], registry: ToolRegistry | None) -> str:
    has_usage = True if registry is None else (registry.get("pc_usage_summary") is not None)
    has_fs = True if registry is None else (registry.get("pc_list_dir") is not None)
    if not (has_usage or has_fs):
        return "PC Awareness: not registered."
    jail = PCJail.from_global_config(cfg)
    aliases = jail.configured_aliases
    if aliases:
        aliases_str = ", ".join(aliases)
        return (
            "PC Awareness: app usage (pc_usage_summary) + read-only pc_* browsing "
            f"in [agent.pc_roots] ({aliases_str})."
        )
    return (
        "PC Awareness: app usage (pc_usage_summary) ready; pc_* folder browsing installed "
        "but no [agent.pc_roots] configured in plugins.toml."
    )


def _format_mcp_line(cfg: Mapping[str, Any], registry: ToolRegistry | None) -> str:
    servers = sorted(parse_mcp_servers(cfg), key=lambda s: s.name)
    if not servers:
        return "- MCP Servers: none configured (lazy-connect on demand when enabled)."

    specs = registry.list_specs(include_blocked=False) if registry is not None else []
    entries: list[str] = []
    for srv in servers:
        if registry is not None:
            prefix = f"mcp:{srv.name}"
            tool_count = sum(1 for sp in specs if sp.source == prefix)
            entries.append(f"{srv.name} ({tool_count} cached tools)")
        else:
            entries.append(srv.name)
    return f"- MCP Servers: {', '.join(entries)} (lazy-connect on demand, 0 idle subprocesses)."


def _format_tools_line(registry: ToolRegistry | None) -> str:
    if registry is None:
        return "- Tools & Guardrails: tool registry unavailable at boot."
    specs = registry.list_specs(include_blocked=False)
    ro_count = sum(1 for sp in specs if sp.tier == ToolTier.READ_ONLY)
    sw_count = sum(1 for sp in specs if sp.tier == ToolTier.SAFE_WRITE)
    app_count = sum(1 for sp in specs if sp.tier == ToolTier.APPROVAL_REQUIRED)
    has_dev = any(sp.is_dev_tool for sp in specs)
    if not specs:
        return (
            f"- Tools & Guardrails: {ro_count} read-only, {sw_count} safe-write, "
            f"and {app_count} approval-required tools registered."
        )

    sources = sorted(
        {
            str(sp.source or "builtin").strip() or "builtin"
            for sp in specs
            if not str(sp.source or "").startswith("mcp:")
        }
    )
    source_labels = [
        "dev (dev_*)" if (src == "dev" and has_dev) else src
        for src in sources
    ]
    if has_dev and "dev" not in sources:
        source_labels.append("dev_*")
    return (
        f"- Tools & Guardrails: {ro_count} read-only, {sw_count} safe-write, and {app_count} "
        f"approval-required tools registered across [{', '.join(source_labels)}] "
        "(full laptop access: PowerShell/UAC shell, full-disk FS CRUD, Win32 OS/apps/windows/clipboard/system, "
        "UIA/SendInput GUI automation + Ctrl+Alt+Esc kill-switch, web search/fetch + two-way Browser Bridge, "
        "timers/background tasks, persona_configure, self_restart; Approval Cards strictly for catastrophic mass-wipe only)."
    )


def _format_projects_line(cfg: Mapping[str, Any], registry: ToolRegistry | None) -> str:
    projects_cfg = cfg.get("projects", {})
    proj_enabled = bool(projects_cfg.get("enabled", True)) if isinstance(projects_cfg, Mapping) else True
    projects_registered = True if registry is None else (registry.get("project_list_roots") is not None)
    if not (proj_enabled and projects_registered):
        return "- Projects (agy): disabled in configuration."

    from core.projects.config import ProjectsConfig

    proj_cfg = ProjectsConfig.from_global_config(cfg)
    if not proj_cfg.roots:
        return (
            "- Projects (agy): project_* tools, Approval Cards, and live progress/Cancel UI are installed, "
            "but no project roots are configured yet (user must add [projects.roots] in plugins.toml)."
        )

    root_aliases = ", ".join(sorted(proj_cfg.roots.keys()))
    auto_state = "enabled" if proj_cfg.allow_auto_mode else "disabled"
    return (
        f"- Projects (agy): create/adopt folders only under configured project roots ({root_aliases}) "
        "after approval; delegate coding to agy CLI as async runs with live progress/Cancel UI "
        f"(plan = no approval; edit/auto need approval; auto_mode={auto_state}); "
        "report status only from project_inspect_run."
    )


def build_static_capability_manifest(
    registry: ToolRegistry | None,
    config: Mapping[str, Any] | None,
    loaded_plugins: Mapping[str, Any] | Iterable[str] | None,
) -> str:
    """Build a deterministic, secret-free boot capability manifest for the static system prompt."""
    cfg = config if isinstance(config, Mapping) else {}

    memory_cfg = cfg.get("memory", {})
    memory_enabled = bool(memory_cfg.get("enabled", True)) if isinstance(memory_cfg, Mapping) else True
    persistence_line = (
        "- Persistence: local WAL SQLite (memories, chat_turns, assistant_activity_log, "
        "focus_sessions, background_jobs, inner_life_state, episodic_diary, open_loops, "
        "daily_engagement, app_usage_daily, rsi_runs, projects, project_runs, rsi_campaigns, rsi_backlog) surviving restarts."
        if memory_enabled
        else "- Persistence: local SQLite persistence is disabled in configuration."
    )

    senses = _collect_active_senses(loaded_plugins)
    senses_line = f"- Active Senses: {', '.join(senses)}." if senses else "- Active Senses: none."

    vision_cfg = cfg.get("vision", {})
    peek_cfg_enabled = bool(vision_cfg.get("allow_assistant_peek", True)) if isinstance(vision_cfg, Mapping) else True
    peek_registered = True if registry is None else (registry.get("screen_peek") is not None)
    if peek_cfg_enabled and peek_registered:
        vision_line = (
            "- Vision: on-demand screen_peek (user-turn only, subject to Privacy Mode and "
            "sensitive-window denylist; never continuous recording)."
        )
    else:
        vision_line = (
            "- Vision: on-demand screen_peek disabled (user-attached screenshots only when Privacy Mode is off)."
        )

    workspaces_line = f"{_format_workspaces_line(cfg)} {_format_pc_awareness_clause(cfg, registry)}"
    mcp_line = _format_mcp_line(cfg, registry)
    tools_line = _format_tools_line(registry)

    worker_cfg = cfg.get("worker", {})
    worker_cfg_enabled = bool(worker_cfg.get("enabled", True)) if isinstance(worker_cfg, Mapping) else True
    worker_registered = True if registry is None else (registry.get("queue_job") is not None)
    if worker_cfg_enabled and worker_registered:
        worker_line = (
            "- Async Worker & Scheduler: immediate background agent tasks (task_run_background), "
            "persistent timers/schedules (schedule_create/list/cancel) under catastrophic fuse, "
            "and off-peak background job queue (read-only curiosity)."
        )
    else:
        worker_line = "- Async Worker: disabled in configuration."

    brain_cfg = cfg.get("brain", {})
    if isinstance(brain_cfg, Mapping):
        primary_prov = str(brain_cfg.get("primary_provider", "deepseek") or "deepseek").strip().lower()
        backup_prov = str(brain_cfg.get("backup_provider", "") or "").strip().lower()
        gem_model = str(brain_cfg.get("gemini_model", "gemini-flash-lite-latest") or "gemini-flash-lite-latest").strip()
        ds_model = str(brain_cfg.get("deepseek_model", "deepseek-flash") or "deepseek-flash").strip()
        raw_pol = str(brain_cfg.get("local_fallback_policy", "emergency_only") or "emergency_only").strip().lower()
        policy = raw_pol if raw_pol in ("emergency_only", "always", "never") else "emergency_only"
    else:
        primary_prov = "deepseek"
        backup_prov = ""
        gem_model = "gemini-flash-lite-latest"
        ds_model = "deepseek-flash"
        policy = "emergency_only"
    if primary_prov == "gemini":
        cloud_desc = (
            f"Gemini ({gem_model}) primary with DeepSeek ({ds_model}) backup"
            if backup_prov == "deepseek"
            else f"Gemini ({gem_model})"
        )
    elif backup_prov == "gemini":
        cloud_desc = f"DeepSeek ({ds_model}) primary with Gemini ({gem_model}) backup"
    else:
        cloud_desc = f"DeepSeek ({ds_model})"
    routing_line = (
        f"- Routing Policy: heavy reasoning, native tools, vision, and background worker jobs require "
        f"{cloud_desc}; local Ollama is strictly emergency text-only backup (policy={policy}), "
        "never used for tools, vision, or worker jobs."
    )

    rsi_cfg = cfg.get("rsi", {})
    rsi_cfg_enabled = bool(rsi_cfg.get("enabled", True)) if isinstance(rsi_cfg, Mapping) else True
    rsi_registered = True if registry is None else (registry.get("rsi_list_runs") is not None)
    if rsi_cfg_enabled and rsi_registered:
        rsi_line = (
            "- Self-Improvement (RSI): parallel isolated git-worktree upgrades & multi-bug campaigns "
            "(rsi_start_upgrade, rsi_start_campaign, rsi_manage_backlog) via agy CLI with automatic native "
            "worktree fallback, two-stage verification (fast per-worktree + full serialized LocalMergeQueue), "
            "batched zero-blink hot-swap restart, and autonomous idle self-improvement; read "
            "skill_read('rsi-playbook') before upgrades (Minimal Root-of-Trust: only launcher.py, "
            "core/tools/catastrophic_fuse.py, secrets/.env, and existing evals/test deletions are immutable)."
        )
    else:
        rsi_line = "- Self-Improvement (RSI): disabled in configuration."

    projects_line = _format_projects_line(cfg, registry)

    grounding_line = (
        "- Tool Grounding Rule: your exact callable tools are in the API tools schema; call self_inspect "
        "(section='capabilities', 'projects', 'pc_awareness', or 'all') whenever asked what features/tools/plugins/roots "
        "were added or what you can do, or when checking live toggles/budgets/queues—never deny an installed capability, "
        "never claim an unconfigured/disabled one is ready, and never invent one not in this manifest or self_inspect."
    )

    return "\n".join(
        [
            "[RUNTIME CAPABILITIES]",
            persistence_line,
            senses_line,
            vision_line,
            workspaces_line,
            mcp_line,
            tools_line,
            worker_line,
            rsi_line,
            projects_line,
            routing_line,
            grounding_line,
        ]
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
    """Build a structured, secret-free live capabilities catalog for self_inspect(section='capabilities')."""
    cfg = config if isinstance(config, Mapping) else {}

    memory_cfg = cfg.get("memory", {})
    memory_enabled = bool(memory_cfg.get("enabled", True)) if isinstance(memory_cfg, Mapping) else True

    vision_cfg = cfg.get("vision", {})
    peek_cfg_enabled = bool(vision_cfg.get("allow_assistant_peek", True)) if isinstance(vision_cfg, Mapping) else True
    peek_registered = True if registry is None else (registry.get("screen_peek") is not None)
    if isinstance(state_info, Mapping) and "allow_assistant_peek" in state_info:
        peek_live = bool(state_info.get("allow_assistant_peek"))
    else:
        peek_live = peek_cfg_enabled
    vision_ready = bool(peek_registered and peek_live)

    has_dev_tools = True if registry is None else any(
        sp.is_dev_tool for sp in registry.list_specs(include_blocked=False)
    )
    ws_aliases = (
        list(workspaces_info.get("aliases") or [])
        if isinstance(workspaces_info, Mapping)
        else []
    )
    if not ws_aliases and isinstance(cfg.get("agent"), Mapping):
        ws_cfg = cfg["agent"].get("workspaces", {})
        if isinstance(ws_cfg, Mapping):
            ws_aliases = sorted(
                str(k).strip().lower()
                for k, v in ws_cfg.items()
                if str(k).strip().lower() not in ("", "default_workspace", "log_globs")
                and v is not None
                and str(v).strip()
            )

    # PC Awareness
    if isinstance(pc_info, Mapping):
        pc_installed = bool(pc_info.get("installed", False))
        pc_roots = sorted(str(a) for a in (pc_info.get("configured_pc_roots") or ()))
        pc_status = str(pc_info.get("status", "disabled") or "disabled")
        pc_configured = bool(pc_info.get("pc_roots_configured", bool(pc_roots)))
        pc_usage_ok = bool(pc_info.get("app_usage_tool_registered", False))
    else:
        pc_usage_ok = True if registry is None else (registry.get("pc_usage_summary") is not None)
        pc_fs_ok = True if registry is None else (registry.get("pc_list_dir") is not None)
        pc_installed = bool(pc_usage_ok or pc_fs_ok)
        pc_roots = PCJail.from_global_config(cfg).configured_aliases
        pc_configured = bool(pc_roots)
        if not pc_installed:
            pc_status = "disabled"
        elif pc_configured:
            pc_status = "ready"
        else:
            pc_status = "installed_unconfigured"

    pc_summary = (
        f"Title-free app usage (pc_usage_summary) and read-only pc_* browsing ready for roots: {', '.join(pc_roots)}."
        if pc_configured
        else (
            "Title-free app usage (pc_usage_summary) is ready; pc_* folder browsing is installed "
            "but [agent.pc_roots] has no roots configured in plugins.toml."
            if pc_usage_ok
            else "PC awareness tools are not registered."
        )
    )

    # Projects (agy)
    if isinstance(projects_info, Mapping):
        proj_installed = bool(projects_info.get("installed", False) and projects_info.get("enabled", True))
        proj_configured = bool(projects_info.get("configured", False))
        proj_status = str(projects_info.get("status", "disabled") or "disabled")
        proj_roots = sorted(str(a) for a in (projects_info.get("configured_roots") or ()))
        proj_auto = bool(projects_info.get("allow_auto_mode", False))
    else:
        from core.projects.config import ProjectsConfig

        raw_proj_cfg = cfg.get("projects", {})
        proj_enabled = bool(raw_proj_cfg.get("enabled", True)) if isinstance(raw_proj_cfg, Mapping) else True
        proj_reg = True if registry is None else (registry.get("project_list_roots") is not None)
        proj_installed = bool(proj_enabled and proj_reg)
        p_cfg = ProjectsConfig.from_global_config(cfg)
        proj_roots = sorted(p_cfg.roots.keys())
        proj_configured = bool(proj_roots)
        proj_auto = bool(p_cfg.allow_auto_mode)
        if not proj_installed:
            proj_status = "disabled"
        elif proj_configured:
            proj_status = "ready"
        else:
            proj_status = "installed_unconfigured"

    if not proj_installed:
        proj_summary = "Projects (agy) is disabled in configuration or tools are not registered."
    elif proj_configured:
        proj_summary = (
            f"project_* tools, Approval Cards, and live progress/Cancel UI are ready for roots "
            f"({', '.join(proj_roots)}); auto_mode={'enabled' if proj_auto else 'disabled'}."
        )
    else:
        proj_summary = (
            "project_* tools, Approval Cards, and live progress/Cancel UI are installed, "
            "but no [projects.roots] are configured in plugins.toml yet."
        )

    # RSI
    if isinstance(rsi_info, Mapping):
        rsi_enabled = bool(rsi_info.get("enabled", True))
    else:
        raw_rsi = cfg.get("rsi", {})
        rsi_enabled = bool(raw_rsi.get("enabled", True)) if isinstance(raw_rsi, Mapping) else True
    rsi_reg = True if registry is None else (registry.get("rsi_list_runs") is not None)
    rsi_ready = bool(rsi_enabled and rsi_reg)

    # Worker
    if isinstance(worker_info, Mapping):
        worker_enabled = bool(worker_info.get("enabled", True))
    else:
        raw_wrk = cfg.get("worker", {})
        worker_enabled = bool(raw_wrk.get("enabled", True)) if isinstance(raw_wrk, Mapping) else True
    worker_reg = True if registry is None else (registry.get("queue_job") is not None)
    worker_ready = bool(worker_enabled and worker_reg)

    # MCP
    if isinstance(mcp_info, Mapping):
        mcp_names = sorted(str(s.get("name", "")) for s in (mcp_info.get("servers") or ()) if s.get("name"))
    else:
        mcp_names = sorted(s.name for s in parse_mcp_servers(cfg))
    mcp_configured = bool(mcp_names)

    # Senses & Rules
    active_senses = _collect_active_senses(loaded_plugins)
    senses_summary = (
        f"Active senses & behavior rules: {', '.join(active_senses)}."
        if active_senses
        else "No sense or behavior rule plugins currently loaded."
    )

    subsystems: dict[str, dict[str, Any]] = {
        "memory_and_continuity": {
            "status": "ready" if memory_enabled else "disabled",
            "installed": True,
            "configured": memory_enabled,
            "summary": (
                "Local WAL SQLite persistence across restarts (memories, chat_turns, assistant_activity_log, "
                "focus_sessions, background_jobs, inner_life_state, episodic_diary, open_loops, "
                "daily_engagement, app_usage_daily, rsi_runs, projects, project_runs)."
                if memory_enabled
                else "Local SQLite persistence is disabled in configuration."
            ),
        },
        "inner_life_and_avatar": {
            "status": "ready",
            "installed": True,
            "configured": True,
            "summary": (
                "5-axis inner life state (energy, curiosity, warmth, focus_sync, restlessness), "
                "circadian props, familiarity tiers, and PySide6 desktop overlay + standalone chat window."
            ),
        },
        "approval_ui": {
            "status": "ready",
            "installed": True,
            "configured": True,
            "summary": (
                "Interactive Approval Cards for APPROVAL_REQUIRED tools and live project progress bar "
                "with Cancel button in the chat window."
            ),
        },
        "vision_screen_peek": {
            "status": "ready" if vision_ready else "disabled",
            "installed": peek_registered,
            "configured": peek_live,
            "summary": (
                "On-demand screen_peek on user turns (guarded by Privacy Mode, fullscreen, and sensitive-window denylist)."
                if vision_ready
                else "On-demand screen_peek is currently disabled."
            ),
        },
        "dev_copilot": {
            "status": "ready" if has_dev_tools else "disabled",
            "installed": has_dev_tools,
            "configured": bool(ws_aliases) if has_dev_tools else False,
            "summary": (
                f"Zero-vision dev_* inspection tools, non-shell dev_run_check presets, and workspace aliases "
                f"({', '.join(ws_aliases) if ws_aliases else 'none'}) plus dynamic project_<id> aliases."
                if has_dev_tools
                else "Dev co-pilot tools are not registered."
            ),
        },
        "pc_awareness": {
            "status": pc_status,
            "installed": pc_installed,
            "configured": pc_configured,
            "summary": pc_summary,
        },
        "projects_agy": {
            "status": proj_status,
            "installed": proj_installed,
            "configured": proj_configured,
            "summary": proj_summary,
        },
        "rsi_self_improvement": {
            "status": "ready" if rsi_ready else "disabled",
            "installed": rsi_reg,
            "configured": rsi_enabled,
            "summary": (
                "Parallel git-worktree self-upgrades & campaigns via agy CLI + native fallback, two-stage "
                "verification, serialized LocalMergeQueue, batched zero-blink hot-swap, and autonomous idle daemon."
                if rsi_ready
                else "Self-Improvement (RSI) is disabled."
            ),
        },
        "async_worker": {
            "status": "ready" if worker_ready else "disabled",
            "installed": worker_reg,
            "configured": worker_enabled,
            "summary": (
                "Off-peak background job queue (repo_diff_audit, study_notes_quiz, episodic_digest, "
                "custom_research_brief) using read-only tools."
                if worker_ready
                else "Async background worker is disabled."
            ),
        },
        "mcp_servers": {
            "status": "ready" if mcp_configured else "installed_unconfigured",
            "installed": True,
            "configured": mcp_configured,
            "summary": (
                f"Lazy-connect MCP servers configured: {', '.join(mcp_names)}."
                if mcp_configured
                else "Lazy-connect MCP client is installed with 0 servers configured in plugins.toml."
            ),
        },
        "senses_and_rules": {
            "status": "ready" if active_senses else "installed_unconfigured",
            "installed": True,
            "configured": bool(active_senses),
            "summary": senses_summary,
        },
    }

    tool_groups: dict[str, list[dict[str, Any]]] = {}
    if registry is not None:
        for sp in registry.list_specs(include_blocked=False):
            src = str(sp.source or "builtin").strip() or "builtin"
            tool_groups.setdefault(src, []).append(
                {
                    "name": sp.name,
                    "tier": sp.tier.value,
                    "dynamic_tier": sp.tier_resolver is not None,
                    "summary": _clean_short_desc(sp.description, max_len=110),
                }
            )
    sorted_tool_groups = {src: tool_groups[src] for src in sorted(tool_groups.keys())}

    return {
        "subsystems": subsystems,
        "tool_groups": sorted_tool_groups,
        "chat_shortcuts": list(_CHAT_SHORTCUTS),
        "honesty_contract": (
            "Report only capabilities present here, in [RUNTIME CAPABILITIES], or in the API tools schema. "
            "Distinguish ready vs installed_unconfigured (needs plugins.toml setup) vs disabled; "
            "never deny installed features or invent nonexistent ones."
        ),
    }


def build_affective_self_digest(
    *,
    state: Any = None,
    memory: Any = None,
    diary_limit: int = 5,
    loop_limit: int = 5,
) -> dict[str, Any]:
    """Build a secret-free, path-free digest of Kiri's consolidated affective self-model (§7.1)."""
    from core.affect import KiriAffectEngine

    aff_eng: KiriAffectEngine | None = None
    if state is not None:
        cand = getattr(state, "affect_engine", None)
        if isinstance(cand, KiriAffectEngine):
            aff_eng = cand
    if aff_eng is None and memory is not None and hasattr(memory, "load_affect_state"):
        try:
            row = memory.load_affect_state()
            if isinstance(row, Mapping):
                aff_eng = KiriAffectEngine.from_db_dict(row)
        except Exception:
            aff_eng = None

    beliefs: list[str] = []
    if aff_eng is not None:
        for raw_b in aff_eng.autobiographical_beliefs[-12:]:
            clean_b = _clean_short_desc(raw_b, max_len=220)
            if clean_b:
                beliefs.append(clean_b)

    eff_diary_limit = max(0, min(14, int(diary_limit)))
    recent_diary: list[dict[str, Any]] = []
    if memory is not None and eff_diary_limit > 0 and hasattr(memory, "list_episodic_diary"):
        try:
            for entry in memory.list_episodic_diary(limit=eff_diary_limit):
                if not isinstance(entry, Mapping):
                    continue
                trust = str(entry.get("source_trust", "trusted_only") or "trusted_only").strip().lower()
                if trust == "external_untrusted":
                    continue
                entry_txt = _clean_short_desc(entry.get("entry_text", ""), max_len=480)
                if not entry_txt:
                    continue
                raw_hls = entry.get("highlights")
                hls = [
                    _clean_short_desc(h, max_len=140)
                    for h in (raw_hls if isinstance(raw_hls, (list, tuple)) else ())
                    if _clean_short_desc(h, max_len=140)
                ][:4]
                raw_sb = entry.get("self_belief_delta")
                sb_delta = [
                    _clean_short_desc(s, max_len=220)
                    for s in (raw_sb if isinstance(raw_sb, (list, tuple)) else ())
                    if _clean_short_desc(s, max_len=220)
                ][:2]
                recent_diary.append(
                    {
                        "diary_date": str(entry.get("diary_date", "") or "").strip(),
                        "entry_text": entry_txt,
                        "highlights": hls,
                        "valence": round(float(entry.get("valence", 0.0) or 0.0), 3),
                        "arousal": round(float(entry.get("arousal", 0.35) or 0.35), 3),
                        "unresolved_tension": round(float(entry.get("unresolved_tension", 0.0) or 0.0), 3),
                        "self_belief_delta": sb_delta,
                    }
                )
        except Exception:
            recent_diary = []

    eff_loop_limit = max(0, min(10, int(loop_limit)))
    active_loops: list[dict[str, Any]] = []
    if memory is not None and eff_loop_limit > 0 and hasattr(memory, "list_open_loops"):
        try:
            for lp in memory.list_open_loops(statuses=("open", "surfaced"), limit=eff_loop_limit):
                if not isinstance(lp, Mapping):
                    continue
                trust = str(lp.get("source_trust", "") or "").strip().lower()
                if trust == "external_untrusted":
                    continue
                topic = _clean_short_desc(lp.get("topic", ""), max_len=100)
                if not topic:
                    continue
                active_loops.append(
                    {
                        "id": int(lp.get("id", 0) or 0),
                        "topic": topic,
                        "context_summary": _clean_short_desc(lp.get("context_summary", ""), max_len=180),
                        "source_type": str(lp.get("source_type", "") or "").strip().lower(),
                        "priority": int(lp.get("priority", 5) or 5),
                        "unresolved_tension": round(float(lp.get("unresolved_tension", 0.0) or 0.0), 3),
                        "rumination_count": int(lp.get("rumination_count", 0) or 0),
                        "subvocal_seed": _clean_short_desc(lp.get("subvocal_seed", ""), max_len=240),
                    }
                )
        except Exception:
            active_loops = []

    relational_baseline: dict[str, Any] = {}
    if aff_eng is not None:
        relational_baseline = {
            "affect_summary": aff_eng.affect_summary(),
        }

    return {
        "autobiographical_beliefs": beliefs,
        "recent_diary": recent_diary,
        "active_open_loops": active_loops,
        "relational_baseline": relational_baseline,
        "grounding_note": (
            "Speak strictly from these lived experiences, consolidated journal memories, and "
            "unresolved moments between you and the user. Never recite numbers, never refer to "
            "a state file, cadence layer, or mood variable, and never deny your feelings as 'software'."
        ),
    }


def format_affective_self_digest_lines(digest: Mapping[str, Any]) -> tuple[str, ...]:
    """Render concise, experiential 1st-person self-model lines for dynamic introspection grounding."""
    if not isinstance(digest, Mapping):
        return ()
    lines: list[str] = []
    beliefs = digest.get("autobiographical_beliefs")
    if isinstance(beliefs, (list, tuple)) and beliefs:
        for b in beliefs[-6:]:
            clean_b = _clean_short_desc(b, max_len=200)
            if clean_b:
                lines.append(f"self_belief: {clean_b}")
    else:
        lines.append("self_belief: (none consolidated yet)")

    diary = digest.get("recent_diary")
    if isinstance(diary, (list, tuple)) and diary:
        for entry in diary[:5]:
            if not isinstance(entry, Mapping):
                continue
            dt = str(entry.get("diary_date", "") or "").strip()
            txt = _clean_short_desc(entry.get("entry_text", ""), max_len=260)
            if txt:
                lines.append(f"journal [{dt}]: {txt}" if dt else f"journal: {txt}")
    else:
        lines.append("journal: (no consolidated diary entries yet)")

    loops = digest.get("active_open_loops")
    if isinstance(loops, (list, tuple)) and loops:
        for lp in loops[:4]:
            if not isinstance(lp, Mapping):
                continue
            topic = _clean_short_desc(lp.get("topic", ""), max_len=90)
            seed = _clean_short_desc(lp.get("subvocal_seed", ""), max_len=160)
            if not topic:
                continue
            if seed:
                lines.append(f"unresolved_thread ({topic}): {seed}")
            else:
                ctx_sum = _clean_short_desc(lp.get("context_summary", ""), max_len=140)
                lines.append(f"unresolved_thread ({topic}): {ctx_sum}" if ctx_sum else f"unresolved_thread: {topic}")

    lines.append(
        "grounding: Speak strictly from your lived experiences and unresolved moments above—never mention a state file, cadence layer, SQLite, or mood variable."
    )
    return tuple(lines)
