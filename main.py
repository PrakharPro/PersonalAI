from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.bus import Event, EventBus, Priority
from core.dialogue import DialogueEngine
from core.gate import InterruptionGate
from core.loader import PluginLoader
from core.rsi.deployer import (
    DEFAULT_RESTART_TURN_WAIT_TIMEOUT_S,
    collect_active_chat_threads,
    emit_terminal_chat_events,
    wait_for_active_chat_turns,
)
from core.self_model import build_static_capability_manifest
from core.state import CompanionState
from plugins.senses._win32 import enable_per_monitor_dpi_awareness
from plugins.senses.idle_hook import get_idle_seconds

logger = logging.getLogger("desktop_friend.main")

EXIT_UPGRADE_RESTART = 42
EXTERNAL_OVERLAY_ENV = "DESKTOP_FRIEND_EXTERNAL_OVERLAY"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _schedule_upgrade_restart_stop(
    ev: Event,
    *,
    bus: EventBus,
    state: Any,
    stop_event: asyncio.Event,
    upgrade_restart_requested: list[bool],
    exit_code_box: list[int],
    restart_task_box: list[asyncio.Task[None] | None],
    terminal_events_emitted_box: list[bool],
    turn_wait_timeout_s: float = DEFAULT_RESTART_TURN_WAIT_TIMEOUT_S,
    flush_delay_s: float = 0.05,
) -> asyncio.Task[None] | None:
    """Handle `system.upgrade_restart_requested` while deferring shutdown until active chat turns finish."""
    logger.info("Upgrade hot-swap restart requested via bus (%s)", ev.payload)
    upgrade_restart_requested[0] = True
    exit_code_box[0] = EXIT_UPGRADE_RESTART

    payload = ev.payload if isinstance(ev.payload, dict) else {}
    if bool(payload.get("terminal_events_emitted", False)):
        terminal_events_emitted_box[0] = True

    active_tids, _ = collect_active_chat_threads(state)
    if not active_tids or bool(payload.get("active_chat_timed_out", False)):
        stop_event.set()
        return None

    existing = restart_task_box[0]
    if existing is not None and not existing.done():
        return existing

    loop = asyncio.get_running_loop()

    async def _defer_stop() -> None:
        try:
            wait_res = await wait_for_active_chat_turns(
                state,
                bus,
                timeout_s=turn_wait_timeout_s,
                stop_event=stop_event,
            )
            if wait_res.get("interrupted"):
                return
            if wait_res.get("timed_out") and wait_res.get("remaining_thread_ids"):
                emitted = emit_terminal_chat_events(
                    bus,
                    wait_res["remaining_thread_ids"],
                    source="main",
                    reason="upgrade_restart",
                )
                if emitted:
                    terminal_events_emitted_box[0] = True
            if hasattr(bus, "drain"):
                await bus.drain(timeout=1.0)
            if flush_delay_s > 0 and not stop_event.is_set():
                await asyncio.sleep(flush_delay_s)
            stop_event.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Deferred upgrade restart wait failed; stopping immediately", exc_info=True)
            stop_event.set()

    task = loop.create_task(_defer_stop(), name="main:deferred_upgrade_restart")
    restart_task_box[0] = task
    return task


def _mark_upgrade_state_verified(upgrade_state_path: Path, *, bound_port: int) -> bool:
    if not upgrade_state_path.is_file():
        return False
    try:
        raw = json.loads(upgrade_state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or bool(raw.get("verified", False)):
            return False
        raw["verified"] = True
        raw["verified_at"] = _utc_now_iso()
        raw["pid"] = os.getpid()
        raw["bound_port"] = int(bound_port)
        tmp = upgrade_state_path.with_name(f".{upgrade_state_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, upgrade_state_path)
        return True
    except Exception:
        logger.warning("Failed marking upgrade_state.json verified", exc_info=True)
        return False


def _ingest_last_rollback_log(rollback_log_path: Path, memory_store: Any) -> bool:
    if not rollback_log_path.is_file() or memory_store is None:
        return False
    try:
        raw = json.loads(rollback_log_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            rollback_log_path.unlink(missing_ok=True)
            return False
        run_id = raw.get("run_id")
        rollback_sha = str(raw.get("rollback_sha", "") or "")[:12]
        reason = str(raw.get("reason", "startup failure") or "startup failure")
        stderr_tail = str(raw.get("stderr_tail", "") or "").strip()
        summary = f"Auto-rolled back to {rollback_sha or 'previous commit'} ({reason})"
        if run_id is not None:
            summary = f"RSI #{run_id}: {summary}"
        if hasattr(memory_store, "log_activity"):
            memory_store.log_activity(
                "rsi_rollback",
                summary[:240],
                target_ids=[int(run_id)] if isinstance(run_id, int) and run_id > 0 else None,
                trigger_source="system",
            )
        if isinstance(run_id, int) and run_id > 0 and hasattr(memory_store, "update_rsi_run"):
            err_detail = f"{reason}: {stderr_tail[-600:]}" if stderr_tail else reason
            memory_store.update_rsi_run(run_id, status="rolled_back", error=err_detail)
        rollback_log_path.unlink(missing_ok=True)
        logger.warning("Recorded RSI rollback in activity log: %s", summary)
        return True
    except Exception:
        logger.warning("Failed ingesting rsi_last_rollback.json", exc_info=True)
        return False


def _load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


async def run_backend(
    *,
    config_path: Path,
    no_overlay: bool = False,
    external_overlay: bool = False,
    debug_events: bool = False,
    log_level_override: str | None = None,
) -> int:
    if sys.platform == "win32":
        enable_per_monitor_dpi_awareness()

    eff_external_overlay = bool(external_overlay or os.environ.get(EXTERNAL_OVERLAY_ENV) == "1")

    cfg = _load_config(config_path)
    app_cfg = cfg.get("app", {})
    ws_cfg = cfg.get("ws", {})
    dialogue_cfg = cfg.get("dialogue", {})
    gate_cfg = cfg.get("gate", {})
    overlay_cfg = cfg.get("overlay", {})
    memory_cfg = cfg.get("memory", {})
    brain_cfg = cfg.get("brain", {})
    agent_cfg = cfg.get("agent", {})
    worker_cfg = cfg.get("worker", {})
    rsi_cfg_raw = cfg.get("rsi", {})
    vision_cfg = cfg.get("vision", {})

    level_name = log_level_override or str(app_cfg.get("log_level", "INFO"))
    _configure_logging(level_name)

    stop_event = asyncio.Event()
    exit_code_box = [0]
    upgrade_restart_requested = [False]
    restart_task_box: list[asyncio.Task[None] | None] = [None]
    terminal_events_emitted_box = [False]
    state_box: list[Any] = [None]
    bus = EventBus()
    loop = asyncio.get_running_loop()
    bus.bind_loop(loop)

    if debug_events:
        def _log_event(ev: Event) -> None:
            logger.info(
                "EVENT topic=%s source=%s priority=%s payload=%s",
                ev.topic,
                ev.source,
                ev.priority,
                ev.payload,
            )

        bus.subscribe("*", _log_event, priority=Priority.LOW, name="main.debug_events")

    def _on_quit_requested(ev: Event) -> None:
        logger.info("Shutdown requested via bus (%s)", ev.payload)
        stop_event.set()

    def _on_upgrade_restart_requested(ev: Event) -> None:
        _schedule_upgrade_restart_stop(
            ev,
            bus=bus,
            state=state_box[0],
            stop_event=stop_event,
            upgrade_restart_requested=upgrade_restart_requested,
            exit_code_box=exit_code_box,
            restart_task_box=restart_task_box,
            terminal_events_emitted_box=terminal_events_emitted_box,
        )

    bus.subscribe(
        "system.quit_requested",
        _on_quit_requested,
        priority=Priority.CRITICAL,
        name="main.quit_requested",
    )
    bus.subscribe(
        "system.upgrade_restart_requested",
        _on_upgrade_restart_requested,
        priority=Priority.CRITICAL,
        name="main.upgrade_restart_requested",
    )

    def _signal_handler(_signum: int, _frame: Any) -> None:
        try:
            loop.call_soon_threadsafe(stop_event.set)
        except RuntimeError:
            pass

    previous_sigint = signal.getsignal(signal.SIGINT)
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    state = CompanionState(
        default_mood=str(app_cfg.get("default_pose", "chill")),
        allow_assistant_peek=bool(vision_cfg.get("allow_assistant_peek", True)),
    )
    state.attach(bus)
    state_box[0] = state

    pool_rel = Path(str(dialogue_cfg.get("pool_path", "data/dialogue_pool.json")))
    pool_path = pool_rel if pool_rel.is_absolute() else (PROJECT_ROOT / pool_rel)
    dialogue = DialogueEngine.from_file(pool_path)
    gate = InterruptionGate(
        bus=bus,
        state=state,
        dialogue=dialogue,
        config=gate_cfg,
        overlay_config=overlay_cfg,
    )

    memory_store: Any = None
    if bool(memory_cfg.get("enabled", True)):
        from core.memory import MemoryStore

        db_rel = Path(str(memory_cfg.get("db_path", "data/memory.db")))
        db_path = db_rel if db_rel.is_absolute() else (PROJECT_ROOT / db_rel)
        memory_store = MemoryStore(db_path=db_path, config=memory_cfg)

    brain: Any = None
    if bool(brain_cfg.get("enabled", True)):
        from core.brain import HybridBrain, load_dotenv

        load_dotenv(PROJECT_ROOT / ".env")
        brain = HybridBrain(brain_cfg, agent_config=agent_cfg)
        state.set_privacy_mode(brain.privacy_mode)

    from core.projects import ProjectJail, ProjectsConfig
    from core.projects.orchestrator import ProjectOrchestrator
    from core.rsi.autonomous import AutonomousRSIDaemon
    from core.rsi.config import RSIConfig
    from core.rsi.deployer import RSIDeployer
    from core.rsi.merge_queue import LocalMergeQueue
    from core.rsi.orchestrator import RSIOrchestrator
    from core.tools.builtins import register_builtin_tools
    from core.tools.code_intel_tools import register_code_intel_tools
    from core.tools.dev_runner import register_dev_runner_tools
    from core.tools.dev_tools import register_dev_tools
    from core.tools.mcp_client import MCPClientManager, parse_mcp_servers
    from core.tools.pc_awareness import register_pc_awareness_tools
    from core.tools.project_tools import register_project_tools
    from core.tools.registry import ToolRegistry
    from core.automations import AutomationEngine, register_automation_tools
    from core.scheduler import TaskScheduler, register_scheduler_tools
    from core.skills import SkillManager, register_skill_tools
    from core.subagents import SubagentManager, register_subagent_tools
    from core.tools.admin_tools import register_admin_tools
    from core.tools.doc_media_tools import register_doc_media_tools
    from core.tools.fs_tools import register_fs_tools
    from core.tools.gui_tools import register_gui_tools, start_gui_kill_hotkey, stop_gui_kill_hotkey
    from core.tools.flashcard_tools import (
        DEFAULT_FLASHCARD_DB_FILENAME,
        FlashcardStore,
        register_flashcard_tools,
    )
    from core.tools.habit_tools import (
        DEFAULT_HABIT_DB_FILENAME,
        HabitStore,
        register_habit_tools,
    )
    from core.tools.keepsake_tools import (
        DEFAULT_KEEPSAKE_DB_FILENAME,
        KeepsakeStore,
        register_keepsake_tools,
    )
    from core.tools.expense_tools import (
        DEFAULT_EXPENSE_DB_FILENAME,
        ExpenseStore,
        register_expense_tools,
    )
    from core.tools.snippet_tools import (
        DEFAULT_SNIPPET_DB_FILENAME,
        SnippetStore,
        register_snippet_tools,
    )
    from core.tools.time_capsule_tools import (
        DEFAULT_TIME_CAPSULE_DB_FILENAME,
        TimeCapsuleStore,
        register_time_capsule_tools,
    )
    from core.tools.os_tools import register_os_tools
    from core.tools.rsi_tools import register_rsi_tools
    from core.tools.self_guard import register_self_guard_tools
    from core.tools.shell_tools import get_background_process_manager, register_shell_tools
    from core.tools.proud_moments_tools import register_proud_moments_tools
    from core.tools.scratchpad_tools import register_scratchpad_tools
    from core.tools.todo_tools import register_todo_tools
    from core.tools.web_tools import register_web_and_browser_tools
    from core.tools.workspace import WorkspaceManager
    from core.worker import BackgroundWorker, register_worker_tools

    workspace_manager = WorkspaceManager.from_global_config(cfg, project_root=PROJECT_ROOT)
    tool_registry = ToolRegistry()
    register_builtin_tools(tool_registry)
    register_dev_tools(tool_registry)
    register_dev_runner_tools(tool_registry, cfg)
    register_worker_tools(tool_registry)
    register_rsi_tools(tool_registry)
    register_pc_awareness_tools(tool_registry)
    register_shell_tools(tool_registry)
    get_background_process_manager().set_event_bus(bus)
    register_fs_tools(tool_registry)
    register_os_tools(tool_registry)
    register_gui_tools(tool_registry)
    register_web_and_browser_tools(tool_registry)
    register_scheduler_tools(tool_registry)
    register_subagent_tools(tool_registry)
    register_admin_tools(tool_registry)
    register_doc_media_tools(tool_registry)
    register_automation_tools(tool_registry)
    register_skill_tools(tool_registry)
    register_self_guard_tools(tool_registry)
    register_code_intel_tools(tool_registry)
    register_scratchpad_tools(tool_registry)
    register_todo_tools(tool_registry)
    register_proud_moments_tools(tool_registry)
    subagent_manager = SubagentManager()
    setattr(state, "subagent_manager", subagent_manager)
    skill_manager = SkillManager()
    setattr(state, "skill_manager", skill_manager)
    mcp_manager = MCPClientManager(
        parse_mcp_servers(cfg),
        cache_path=PROJECT_ROOT / "data" / "mcp_tool_cache.json",
    )
    cached_mcp_count = mcp_manager.load_cached_tools(tool_registry)
    if cached_mcp_count:
        logger.info("Loaded %d cached MCP tool(s) with 0 active subprocesses", cached_mcp_count)

    rsi_config = RSIConfig.from_mapping(rsi_cfg_raw, worker_cfg=worker_cfg)
    rsi_orchestrator: RSIOrchestrator | None = None
    rsi_deployer: RSIDeployer | None = None
    if memory_store is not None:
        rsi_orchestrator = RSIOrchestrator(
            repo_root=PROJECT_ROOT,
            memory=memory_store,
            brain=brain,
            bus=bus,
            state=state,
            config=rsi_config,
        )
        rsi_deployer = RSIDeployer(
            repo_root=PROJECT_ROOT,
            memory=memory_store,
            bus=bus,
            state=state,
            upgrade_state_path=PROJECT_ROOT / "data" / "upgrade_state.json",
            expected_target_branch=rsi_config.target_branch,
            allow_untracked_files=rsi_config.allow_untracked_files,
            auto_checkout_target_branch=rsi_config.auto_checkout_target_branch,
        )
        rsi_orchestrator.set_deployer(rsi_deployer)

    data_dir = (
        Path(memory_store.db_path).resolve().parent
        if memory_store is not None
        and getattr(memory_store, "db_path", None) is not None
        and str(memory_store.db_path) != ":memory:"
        else (PROJECT_ROOT / "data")
    )
    keepsake_cfg = cfg.get("keepsake", {})
    keepsake_rel_raw = (
        str(keepsake_cfg.get("db_path", "") or "").strip()
        if isinstance(keepsake_cfg, dict)
        else ""
    )
    if keepsake_rel_raw:
        keepsake_rel = Path(keepsake_rel_raw)
        keepsake_db_path = keepsake_rel if keepsake_rel.is_absolute() else (PROJECT_ROOT / keepsake_rel)
    else:
        keepsake_db_path = data_dir / DEFAULT_KEEPSAKE_DB_FILENAME
    keepsake_store = KeepsakeStore(db_path=keepsake_db_path)
    setattr(state, "keepsake_store", keepsake_store)
    register_keepsake_tools(tool_registry, store=keepsake_store)
    expense_cfg = cfg.get("expense", {})
    expense_rel_raw = (
        str(expense_cfg.get("db_path", "") or "").strip()
        if isinstance(expense_cfg, dict)
        else ""
    )
    if expense_rel_raw:
        expense_rel = Path(expense_rel_raw)
        expense_db_path = expense_rel if expense_rel.is_absolute() else (PROJECT_ROOT / expense_rel)
    else:
        expense_db_path = data_dir / DEFAULT_EXPENSE_DB_FILENAME
    expense_store = ExpenseStore(db_path=expense_db_path)
    setattr(state, "expense_store", expense_store)
    register_expense_tools(tool_registry, store=expense_store)
    flashcard_cfg = cfg.get("flashcard", {})
    flashcard_rel_raw = (
        str(flashcard_cfg.get("db_path", "") or "").strip()
        if isinstance(flashcard_cfg, dict)
        else ""
    )
    if flashcard_rel_raw:
        flashcard_rel = Path(flashcard_rel_raw)
        flashcard_db_path = (
            flashcard_rel if flashcard_rel.is_absolute() else (PROJECT_ROOT / flashcard_rel)
        )
    else:
        flashcard_db_path = data_dir / DEFAULT_FLASHCARD_DB_FILENAME
    flashcard_store = FlashcardStore(db_path=flashcard_db_path)
    setattr(state, "flashcard_store", flashcard_store)
    register_flashcard_tools(tool_registry, store=flashcard_store)
    habit_cfg = cfg.get("habit", {})
    habit_rel_raw = (
        str(habit_cfg.get("db_path", "") or "").strip()
        if isinstance(habit_cfg, dict)
        else ""
    )
    if habit_rel_raw:
        habit_rel = Path(habit_rel_raw)
        habit_db_path = habit_rel if habit_rel.is_absolute() else (PROJECT_ROOT / habit_rel)
    else:
        habit_db_path = data_dir / DEFAULT_HABIT_DB_FILENAME
    habit_store = HabitStore(db_path=habit_db_path)
    setattr(state, "habit_store", habit_store)
    register_habit_tools(tool_registry, store=habit_store)
    snippet_cfg = cfg.get("snippet", {})
    snippet_rel_raw = (
        str(snippet_cfg.get("db_path", "") or "").strip()
        if isinstance(snippet_cfg, dict)
        else ""
    )
    if snippet_rel_raw:
        snippet_rel = Path(snippet_rel_raw)
        snippet_db_path = snippet_rel if snippet_rel.is_absolute() else (PROJECT_ROOT / snippet_rel)
    else:
        snippet_db_path = data_dir / DEFAULT_SNIPPET_DB_FILENAME
    snippet_store = SnippetStore(db_path=snippet_db_path)
    setattr(state, "snippet_store", snippet_store)
    register_snippet_tools(tool_registry, store=snippet_store)
    time_capsule_cfg = cfg.get("time_capsule", {})
    time_capsule_rel_raw = (
        str(time_capsule_cfg.get("db_path", "") or "").strip()
        if isinstance(time_capsule_cfg, dict)
        else ""
    )
    if time_capsule_rel_raw:
        time_capsule_rel = Path(time_capsule_rel_raw)
        time_capsule_db_path = (
            time_capsule_rel if time_capsule_rel.is_absolute() else (PROJECT_ROOT / time_capsule_rel)
        )
    else:
        time_capsule_db_path = data_dir / DEFAULT_TIME_CAPSULE_DB_FILENAME
    time_capsule_store = TimeCapsuleStore(db_path=time_capsule_db_path)
    setattr(state, "time_capsule_store", time_capsule_store)
    register_time_capsule_tools(tool_registry, store=time_capsule_store)
    projects_config = ProjectsConfig.from_global_config(
        cfg,
        rsi_cfg=rsi_config,
        project_root=PROJECT_ROOT,
        rsi_worktrees_root=rsi_orchestrator._worktrees_root() if rsi_orchestrator is not None else None,
    )
    project_jail = ProjectJail(
        projects_config,
        project_root=PROJECT_ROOT,
        rsi_worktrees_root=rsi_orchestrator._worktrees_root() if rsi_orchestrator is not None else None,
    )
    project_orchestrator: ProjectOrchestrator | None = None
    if memory_store is not None:
        project_orchestrator = ProjectOrchestrator(
            config=projects_config,
            jail=project_jail,
            memory=memory_store,
            bus=bus,
            state=state,
            brain=brain,
            rsi_orchestrator=rsi_orchestrator,
            data_dir=data_dir,
        )
    register_project_tools(
        tool_registry,
        orchestrator=project_orchestrator,
        config=projects_config,
    )

    rsi_merge_queue: LocalMergeQueue | None = None
    autonomous_rsi_daemon: AutonomousRSIDaemon | None = None
    if rsi_orchestrator is not None and rsi_deployer is not None and memory_store is not None:
        rsi_merge_queue = LocalMergeQueue(
            repo_root=PROJECT_ROOT,
            memory=memory_store,
            verifier=rsi_orchestrator.verifier,
            deployer=rsi_deployer,
            orchestrator=rsi_orchestrator,
            project_orchestrator=project_orchestrator,
            subagent_manager=subagent_manager,
            bus=bus,
            target_branch=rsi_config.target_branch,
        )
        rsi_orchestrator.set_merge_queue(rsi_merge_queue)
        setattr(state, "rsi_merge_queue", rsi_merge_queue)
        autonomous_rsi_daemon = AutonomousRSIDaemon(
            repo_root=PROJECT_ROOT,
            memory=memory_store,
            orchestrator=rsi_orchestrator,
            bus=bus,
            state=state,
            project_orchestrator=project_orchestrator,
            config=rsi_config,
        )
        setattr(state, "autonomous_rsi_daemon", autonomous_rsi_daemon)

    worker: BackgroundWorker | None = None
    if memory_store is not None:
        worker = BackgroundWorker(
            memory=memory_store,
            brain=brain,
            registry=tool_registry,
            bus=bus,
            state=state,
            workspace_manager=workspace_manager,
            config=worker_cfg,
            global_config=cfg,
            mcp_manager=mcp_manager,
            rsi_orchestrator=rsi_orchestrator,
            rsi_deployer=rsi_deployer,
            project_orchestrator=project_orchestrator,
            idle_provider=get_idle_seconds,
        )

    from core.voice import VoiceEngine

    voice_engine = VoiceEngine()
    setattr(state, "voice_engine", voice_engine)
    _main_loop = asyncio.get_running_loop()

    def _on_voice_state(v_state: str, v_level: float, v_live: bool) -> None:
        try:
            _main_loop.call_soon_threadsafe(
                bus.emit_nowait,
                Event(
                    topic="voice.state",
                    payload={"state": str(v_state), "level": float(v_level), "live_mode": bool(v_live)},
                    source="voice",
                ),
            )
        except Exception:
            pass

    def _on_voice_ptt_hotkey() -> None:
        try:
            _main_loop.call_soon_threadsafe(
                bus.emit_nowait,
                Event(topic="voice.cmd.voice_ptt", payload={}, source="hotkey", priority=Priority.HIGH),
            )
        except Exception:
            pass

    voice_engine.set_state_callback(_on_voice_state)
    p_init = getattr(state, "persona_settings", None)
    if p_init is not None and bool(getattr(p_init, "voice_enabled", False)):
        voice_engine.set_enabled(
            True,
            hotkey=str(getattr(p_init, "voice_hotkey", "ctrl+alt+v") or "ctrl+alt+v"),
            on_ptt_toggle=_on_voice_ptt_hotkey,
        )

    scheduler: TaskScheduler | None = None
    automation_engine: AutomationEngine | None = None
    if memory_store is not None:
        scheduler = TaskScheduler(memory=memory_store, worker=worker, bus=bus)
        setattr(state, "scheduler", scheduler)
        automation_engine = AutomationEngine(memory=memory_store, bus=bus)
        setattr(state, "automation_engine", automation_engine)

    gate.attach_intelligence(brain=brain, memory=memory_store)

    loader = PluginLoader(
        bus=bus,
        config_path=config_path,
        plugins_root=PROJECT_ROOT / "plugins",
        stop_event=stop_event,
        state=state,
        gate=gate,
        dialogue=dialogue,
        memory=memory_store,
        brain=brain,
        tools=tool_registry,
        mcp_manager=mcp_manager,
        workspace_manager=workspace_manager,
        worker=worker,
        rsi_orchestrator=rsi_orchestrator,
        rsi_deployer=rsi_deployer,
        project_orchestrator=project_orchestrator,
    )

    overlay_proc: subprocess.Popen[bytes] | None = None
    try:
        if memory_store is not None:
            await asyncio.to_thread(memory_store.initialize)
            if autonomous_rsi_daemon is not None:
                await autonomous_rsi_daemon.ingest_rollback_autopsy()
            await asyncio.to_thread(
                _ingest_last_rollback_log,
                PROJECT_ROOT / "data" / "rsi_last_rollback.json",
                memory_store,
            )
            if hasattr(memory_store, "recover_interrupted_rsi_runs"):
                await asyncio.to_thread(memory_store.recover_interrupted_rsi_runs)
            contract_max_h = max(0.0, float(memory_cfg.get("contract_resume_max_hours", 6.0)))
            snapshot = await asyncio.to_thread(memory_store.load_runtime_state)
            rehydrate_res = state.apply_runtime_snapshot(
                snapshot,
                contract_resume_max_hours=contract_max_h,
            )
            if brain is not None:
                brain.set_privacy_mode(state.privacy_mode)
            if rehydrate_res.get("contract_expired"):
                await asyncio.to_thread(
                    memory_store.save_runtime_state,
                    state.to_runtime_snapshot(),
                )
            if hasattr(memory_store, "load_affect_state"):
                affect_row = await asyncio.to_thread(memory_store.load_affect_state)
                if affect_row is not None:
                    state.rehydrate_affect_state(affect_row)
        if project_orchestrator is not None:
            await project_orchestrator.start()
        await gate.start()
        started = await loader.start_all()
        logger.info("Loaded plugins: %s", ", ".join(started) if started else "(none)")
        if brain is not None:
            manifest = build_static_capability_manifest(
                tool_registry,
                loader.global_config or cfg,
                loader.loaded_plugins,
            )
            brain.set_static_capability_manifest(manifest)
        if worker is not None:
            worker.loaded_plugins = loader.loaded_plugins
            worker.load_errors = tuple(loader.load_errors)
            await worker.start()
        if scheduler is not None:
            await scheduler.start()
        if automation_engine is not None:
            await automation_engine.start()
        if autonomous_rsi_daemon is not None:
            await autonomous_rsi_daemon.start()
        start_gui_kill_hotkey(bus=bus)
        if worker is not None:
            bus.subscribe(
                "state.privacy_mode.set",
                lambda ev: worker.wake() if not bool(ev.payload.get("enabled", False)) else None,
                priority=Priority.LOW,
                name="main.worker_privacy_wake",
            )
            bus.subscribe(
                "sense.idle.threshold",
                lambda _ev: worker.wake(),
                priority=Priority.LOW,
                name="main.worker_idle_wake",
            )

        avatar_reaction = loader.loaded_plugins.get("reaction.avatar_ws")
        bound_ws_port = int(ws_cfg.get("port", 8765))
        if avatar_reaction is not None and avatar_reaction.instance is not None:
            bp = getattr(avatar_reaction.instance, "bound_port", 0)
            if bp:
                bound_ws_port = int(bp)

        wb_cfg = cfg.get("workbench", {}) if isinstance(cfg.get("workbench"), dict) else {}
        workbench_server: Any = None
        if bool(wb_cfg.get("enabled", True)):
            try:
                from core.web_server import WorkbenchContext, WorkbenchServer

                bb_entry = loader.loaded_plugins.get("sense.browser_bridge")
                bb_inst = getattr(bb_entry, "instance", bb_entry) if bb_entry is not None else None
                ws_host_eff = str(ws_cfg.get("host", "127.0.0.1"))
                wctx = WorkbenchContext(
                    bus=bus,
                    state=state,
                    memory=memory_store,
                    brain=brain,
                    config=loader.global_config or cfg,
                    tools=tool_registry,
                    mcp_manager=mcp_manager,
                    project_orchestrator=project_orchestrator,
                    subagent_manager=subagent_manager,
                    worker=worker,
                    rsi_orchestrator=rsi_orchestrator,
                    automation_engine=getattr(state, "automation_engine", None),
                    skill_manager=getattr(state, "skill_manager", None),
                    browser_bridge=bb_inst,
                    ws_url=f"ws://{ws_host_eff}:{bound_ws_port}",
                )
                workbench_server = WorkbenchServer(
                    wctx,
                    host=str(wb_cfg.get("host", "127.0.0.1")),
                    port=int(wb_cfg.get("port", 8768)),
                )
                await workbench_server.start()
            except Exception:
                logger.warning("Failed starting Kiri Workbench HTTP gateway", exc_info=True)
                workbench_server = None

        verified_now = await asyncio.to_thread(
            _mark_upgrade_state_verified,
            PROJECT_ROOT / "data" / "upgrade_state.json",
            bound_port=bound_ws_port,
        )
        if verified_now and rsi_config.auto_push_after_boot_verify:
            def _safe_boot_push() -> None:
                try:
                    from core.tools.workspace import hidden_window_creationflags

                    branch_proc = subprocess.run(
                        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                        cwd=str(PROJECT_ROOT),
                        capture_output=True,
                        text=True,
                        timeout=15.0,
                        check=False,
                        **hidden_window_creationflags(),
                    )
                    cur_branch = (branch_proc.stdout or "").strip()
                    if cur_branch != rsi_config.target_branch:
                        logger.warning(
                            "Skipping auto_push_after_boot_verify: on branch %r != %r",
                            cur_branch,
                            rsi_config.target_branch,
                        )
                        return
                    push_proc = subprocess.run(
                        ["git", "push", "origin", rsi_config.target_branch],
                        cwd=str(PROJECT_ROOT),
                        capture_output=True,
                        text=True,
                        timeout=60.0,
                        check=False,
                        **hidden_window_creationflags(),
                    )
                    if push_proc.returncode == 0:
                        logger.info("Auto-pushed verified upgrade to origin/%s", rsi_config.target_branch)
                    else:
                        logger.warning(
                            "auto_push_after_boot_verify failed (rc=%d): %s",
                            push_proc.returncode,
                            (push_proc.stderr or push_proc.stdout or "").strip()[:300],
                        )
                except Exception:
                    logger.warning("auto_push_after_boot_verify raised exception", exc_info=True)

            await asyncio.to_thread(_safe_boot_push)

        auto_launch = bool(app_cfg.get("auto_launch_overlay", True))
        if auto_launch and not no_overlay and not eff_external_overlay:
            ws_host = str(ws_cfg.get("host", "127.0.0.1"))
            ws_port = bound_ws_port

            cmd = [
                sys.executable,
                str(PROJECT_ROOT / "ui" / "overlay.py"),
                "--ws-url",
                f"ws://{ws_host}:{ws_port}",
                "--config",
                str(config_path),
            ]
            overlay_proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))
            logger.info("Launched detached overlay process (pid=%d)", overlay_proc.pid)

        await bus.publish(Event(topic="system.started", source="main", priority=Priority.HIGH))
        await stop_event.wait()
        return int(exit_code_box[0])
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)

        pending_restart_task = restart_task_box[0]
        if pending_restart_task is not None and not pending_restart_task.done():
            pending_restart_task.cancel()
            try:
                await pending_restart_task
            except asyncio.CancelledError:
                pass
        if rsi_deployer is not None:
            rsi_deployer.cancel_pending_restart()

        if upgrade_restart_requested[0] and not terminal_events_emitted_box[0]:
            remaining_chat_tids, _ = collect_active_chat_threads(state)
            if remaining_chat_tids:
                emitted_tids = emit_terminal_chat_events(
                    bus,
                    remaining_chat_tids,
                    source="main",
                    reason="upgrade_restart",
                )
                if emitted_tids:
                    terminal_events_emitted_box[0] = True
                    await bus.drain(timeout=1.0)
                    await asyncio.sleep(0.05)

        if upgrade_restart_requested[0] and eff_external_overlay:
            avatar_reaction_stop = loader.loaded_plugins.get("reaction.avatar_ws")
            if avatar_reaction_stop is not None and avatar_reaction_stop.instance is not None:
                suppress_fn = getattr(avatar_reaction_stop.instance, "suppress_shutdown_broadcast", None)
                if callable(suppress_fn):
                    suppress_fn(True)

        await bus.publish(Event(topic="system.stopping", source="main", priority=Priority.HIGH))
        voice_engine.set_enabled(False)
        stop_gui_kill_hotkey()
        await get_background_process_manager().shutdown_all()
        await subagent_manager.shutdown()
        if workbench_server is not None:
            await workbench_server.stop()
        if automation_engine is not None:
            await automation_engine.stop()
        if scheduler is not None:
            await scheduler.stop()
        try:
            from core.tools.browser_playwright import get_playwright_controller

            await get_playwright_controller().close()
        except Exception:
            pass
        if worker is not None:
            await worker.stop()
        if project_orchestrator is not None:
            await project_orchestrator.stop()
        if autonomous_rsi_daemon is not None:
            await autonomous_rsi_daemon.stop()
        if rsi_merge_queue is not None:
            await rsi_merge_queue.stop()
        if rsi_orchestrator is not None:
            await rsi_orchestrator.stop()
        await loader.stop_all()
        await gate.stop()
        state.detach()
        await bus.shutdown(timeout=2.0)
        await mcp_manager.close()
        if brain is not None:
            await brain.close()
        if memory_store is not None:
            if hasattr(memory_store, "save_affect_state"):
                try:
                    await asyncio.to_thread(memory_store.save_affect_state, state.affect_engine)
                except Exception:
                    logger.warning("Failed persisting affect_state on shutdown", exc_info=True)
            await asyncio.to_thread(memory_store.close)
        if keepsake_store is not None:
            await asyncio.to_thread(keepsake_store.close)
        if expense_store is not None:
            await asyncio.to_thread(expense_store.close)
        if flashcard_store is not None:
            await asyncio.to_thread(flashcard_store.close)
        if habit_store is not None:
            await asyncio.to_thread(habit_store.close)
        if snippet_store is not None:
            await asyncio.to_thread(snippet_store.close)
        if time_capsule_store is not None:
            await asyncio.to_thread(time_capsule_store.close)

        if overlay_proc is not None and overlay_proc.poll() is None:
            try:
                overlay_proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                overlay_proc.terminate()
                try:
                    overlay_proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    overlay_proc.kill()
                    overlay_proc.wait(timeout=1.0)
        logger.info("Desktop Friend shut down cleanly")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend Phase 1 Runtime")
    parser.add_argument(
        "--config",
        default=str(PROJECT_ROOT / "plugins.toml"),
        help="Path to plugins.toml",
    )
    parser.add_argument("--no-overlay", action="store_true", help="Do not auto-launch ui/overlay.py")
    parser.add_argument(
        "--external-overlay",
        action="store_true",
        help="Overlay is owned externally by launcher.py (do not spawn or kill it)",
    )
    parser.add_argument("--debug-events", action="store_true", help="Log all EventBus events")
    parser.add_argument("--log-level", default=None, help="Override log level (e.g. DEBUG, INFO)")
    args = parser.parse_args(argv)

    try:
        return asyncio.run(
            run_backend(
                config_path=Path(args.config).resolve(),
                no_overlay=args.no_overlay,
                external_overlay=args.external_overlay,
                debug_events=args.debug_events,
                log_level_override=args.log_level,
            )
        )
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
