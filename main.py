from __future__ import annotations

import argparse
import asyncio
import logging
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
from core.self_model import build_static_capability_manifest
from core.state import CompanionState
from plugins.senses._win32 import enable_per_monitor_dpi_awareness

logger = logging.getLogger("desktop_friend.main")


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
    debug_events: bool = False,
    log_level_override: str | None = None,
) -> int:
    if sys.platform == "win32":
        enable_per_monitor_dpi_awareness()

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
    vision_cfg = cfg.get("vision", {})

    level_name = log_level_override or str(app_cfg.get("log_level", "INFO"))
    _configure_logging(level_name)

    stop_event = asyncio.Event()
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

    bus.subscribe(
        "system.quit_requested",
        _on_quit_requested,
        priority=Priority.CRITICAL,
        name="main.quit_requested",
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

    from core.tools.builtins import register_builtin_tools
    from core.tools.dev_runner import register_dev_runner_tools
    from core.tools.dev_tools import register_dev_tools
    from core.tools.mcp_client import MCPClientManager, parse_mcp_servers
    from core.tools.registry import ToolRegistry
    from core.tools.workspace import WorkspaceManager
    from core.worker import BackgroundWorker, register_worker_tools

    workspace_manager = WorkspaceManager.from_global_config(cfg, project_root=PROJECT_ROOT)
    tool_registry = ToolRegistry()
    register_builtin_tools(tool_registry)
    register_dev_tools(tool_registry)
    register_dev_runner_tools(tool_registry, cfg)
    register_worker_tools(tool_registry)
    mcp_manager = MCPClientManager(
        parse_mcp_servers(cfg),
        cache_path=PROJECT_ROOT / "data" / "mcp_tool_cache.json",
    )
    cached_mcp_count = mcp_manager.load_cached_tools(tool_registry)
    if cached_mcp_count:
        logger.info("Loaded %d cached MCP tool(s) with 0 active subprocesses", cached_mcp_count)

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
        )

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
    )

    overlay_proc: subprocess.Popen[bytes] | None = None
    try:
        if memory_store is not None:
            await asyncio.to_thread(memory_store.initialize)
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
            await worker.start()
            bus.subscribe(
                "state.privacy_mode.set",
                lambda ev: worker.wake() if not bool(ev.payload.get("enabled", False)) else None,
                priority=Priority.LOW,
                name="main.worker_privacy_wake",
            )

        auto_launch = bool(app_cfg.get("auto_launch_overlay", True))
        if auto_launch and not no_overlay:
            ws_host = str(ws_cfg.get("host", "127.0.0.1"))
            ws_port = int(ws_cfg.get("port", 8765))
            avatar_reaction = loader.loaded_plugins.get("reaction.avatar_ws")
            if avatar_reaction is not None and avatar_reaction.instance is not None:
                bound_port = getattr(avatar_reaction.instance, "bound_port", 0)
                if bound_port:
                    ws_port = int(bound_port)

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
        return 0
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)

        await bus.publish(Event(topic="system.stopping", source="main", priority=Priority.HIGH))
        if worker is not None:
            await worker.stop()
        await loader.stop_all()
        await gate.stop()
        state.detach()
        await bus.shutdown(timeout=2.0)
        await mcp_manager.close()
        if brain is not None:
            await brain.close()
        if memory_store is not None:
            await asyncio.to_thread(memory_store.close)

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
    parser.add_argument("--debug-events", action="store_true", help="Log all EventBus events")
    parser.add_argument("--log-level", default=None, help="Override log level (e.g. DEBUG, INFO)")
    args = parser.parse_args(argv)

    try:
        return asyncio.run(
            run_backend(
                config_path=Path(args.config).resolve(),
                no_overlay=args.no_overlay,
                debug_events=args.debug_events,
                log_level_override=args.log_level,
            )
        )
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
