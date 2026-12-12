from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

from core.tools.mcp_client import parse_mcp_servers
from core.tools.registry import ToolRegistry, ToolTier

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

_PERCEPTION_RULE_LABELS: Final[dict[str, str]] = {
    "auto_focus": "auto_focus (auto-focus detector)",
    "debug_spiral": "debug_spiral (debug thrash detector)",
    "episodic_recall": "episodic_recall (episodic recall)",
    "stuck_vs_dodging": "stuck_vs_dodging (stuck-vs-dodging classifier)",
    "study_copilot": "study_copilot (study copilot)",
}


def _collect_active_senses(loaded_plugins: Mapping[str, Any] | Iterable[str] | None) -> list[str]:
    if loaded_plugins is None:
        return []
    keys = loaded_plugins.keys() if isinstance(loaded_plugins, Mapping) else loaded_plugins
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_key in keys:
        key = str(raw_key).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        if key.startswith("sense."):
            name = key[6:]
            label = _SENSE_LABELS.get(name, name)
            items.append((key, label))
        elif key.startswith("rule."):
            name = key[5:]
            if name in _PERCEPTION_RULE_LABELS:
                items.append((key, _PERCEPTION_RULE_LABELS[name]))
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
    if has_dev:
        return (
            f"- Tools & Guardrails: {ro_count} read-only, {sw_count} safe-write, and {app_count} approval-required tools "
            "registered (including zero-vision dev_* inspection and non-shell check presets)."
        )
    return (
        f"- Tools & Guardrails: {ro_count} read-only, {sw_count} safe-write, and {app_count} approval-required tools registered."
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
        "daily_engagement, app_usage_daily) surviving restarts."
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

    workspaces_line = _format_workspaces_line(cfg)
    mcp_line = _format_mcp_line(cfg, registry)
    tools_line = _format_tools_line(registry)

    worker_cfg = cfg.get("worker", {})
    worker_cfg_enabled = bool(worker_cfg.get("enabled", True)) if isinstance(worker_cfg, Mapping) else True
    worker_registered = True if registry is None else (registry.get("queue_job") is not None)
    if worker_cfg_enabled and worker_registered:
        worker_line = (
            "- Async Worker: off-peak background job queue (repo_diff_audit, study_notes_quiz, "
            "episodic_digest, custom_research_brief; read-only tools only)."
        )
    else:
        worker_line = "- Async Worker: disabled in configuration."

    brain_cfg = cfg.get("brain", {})
    if isinstance(brain_cfg, Mapping):
        ds_model = str(brain_cfg.get("deepseek_model", "deepseek-flash") or "deepseek-flash").strip()
        raw_pol = str(brain_cfg.get("local_fallback_policy", "emergency_only") or "emergency_only").strip().lower()
        policy = raw_pol if raw_pol in ("emergency_only", "always", "never") else "emergency_only"
    else:
        ds_model = "deepseek-flash"
        policy = "emergency_only"
    routing_line = (
        f"- Routing Policy: heavy reasoning, native tools, vision, and background worker jobs require "
        f"DeepSeek ({ds_model}); local Ollama is strictly emergency text-only backup (policy={policy}), "
        "never used for tools, vision, or worker jobs."
    )

    rsi_cfg = cfg.get("rsi", {})
    rsi_cfg_enabled = bool(rsi_cfg.get("enabled", True)) if isinstance(rsi_cfg, Mapping) else True
    rsi_registered = True if registry is None else (registry.get("rsi_list_runs") is not None)
    if rsi_cfg_enabled and rsi_registered:
        rsi_line = (
            "- Self-Improvement (RSI): isolated worktree upgrades via agy CLI + independent pytest/eval/resource "
            "verification (explicit user approval required to merge)."
        )
    else:
        rsi_line = "- Self-Improvement (RSI): disabled in configuration."

    grounding_line = (
        "- Tool Grounding Rule: your exact callable tools are in the API tools schema; call self_inspect "
        "whenever you need live toggles, budgets, or current queue state—never claim you lack a capability "
        "listed here or invent one that isn't."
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
            routing_line,
            grounding_line,
        ]
    )
