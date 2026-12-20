from __future__ import annotations

import asyncio
from collections.abc import Mapping
import importlib.util
import inspect
import logging
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from core.bus import Event, EventBus, Priority

logger = logging.getLogger(__name__)

PluginKind = Literal["sense", "rule", "reaction"]

MAX_LOAD_ERRORS: int = 100

_KIND_DIR_MAP: tuple[tuple[PluginKind, str, str], ...] = (
    ("reaction", "reactions", "reactions"),
    ("rule", "rules", "rules"),
    ("sense", "senses", "senses"),
)


@dataclass(frozen=True, slots=True)
class PluginSpec:
    """Metadata attached to plugin classes or async functions by decorators."""

    kind: PluginKind
    name: str
    target: Any
    subscribes: tuple[str, ...] = ()
    priority: int = Priority.NORMAL
    description: str = ""


@dataclass(slots=True)
class PluginContext:
    """Runtime context passed to plugins on start."""

    bus: EventBus
    config: dict[str, Any]
    global_config: dict[str, Any]
    stop_event: asyncio.Event
    logger: logging.Logger
    state: Any = None
    gate: Any = None
    dialogue: Any = None
    memory: Any = None
    brain: Any = None
    tools: Any = None
    mcp_manager: Any = None
    workspace_manager: Any = None
    worker: Any = None
    rsi_orchestrator: Any = None
    rsi_deployer: Any = None
    project_orchestrator: Any = None
    loaded_plugins: dict[str, Any] = field(default_factory=dict)
    load_errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _LoadedPlugin:
    spec: PluginSpec
    instance: Any = None
    unsubscribers: list[Callable[[], None]] = field(default_factory=list)
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)


def _attach_spec(
    target: Any,
    kind: PluginKind,
    name: str,
    *,
    subscribes: tuple[str, ...] | list[str] = (),
    priority: int = Priority.NORMAL,
    description: str = "",
) -> Any:
    spec = PluginSpec(
        kind=kind,
        name=name,
        target=target,
        subscribes=tuple(subscribes),
        priority=int(priority),
        description=description,
    )
    setattr(target, "_plugin_spec", spec)
    return target


def sense(name: str, *, description: str = "") -> Callable[[Any], Any]:
    """Mark a class or async function as a Sense plugin."""

    def decorator(target: Any) -> Any:
        return _attach_spec(target, "sense", name, description=description)

    return decorator


def rule(
    name: str,
    *,
    subscribes: tuple[str, ...] | list[str] = (),
    priority: int = Priority.NORMAL,
    description: str = "",
) -> Callable[[Any], Any]:
    """Mark a class or async function as a Rule plugin."""

    def decorator(target: Any) -> Any:
        return _attach_spec(
            target,
            "rule",
            name,
            subscribes=subscribes,
            priority=priority,
            description=description,
        )

    return decorator


def reaction(
    name: str,
    *,
    subscribes: tuple[str, ...] | list[str] = (),
    priority: int = Priority.NORMAL,
    description: str = "",
) -> Callable[[Any], Any]:
    """Mark a class or async function as a Reaction plugin."""

    def decorator(target: Any) -> Any:
        return _attach_spec(
            target,
            "reaction",
            name,
            subscribes=subscribes,
            priority=priority,
            description=description,
        )

    return decorator


class PluginLoader:
    """Discovers, configures, starts concurrently per tier, and cleanly stops decorated plugins."""

    def __init__(
        self,
        bus: EventBus,
        config_path: Path | str,
        plugins_root: Path | str,
        stop_event: asyncio.Event | None = None,
        *,
        global_config: Mapping[str, Any] | None = None,
        state: Any = None,
        gate: Any = None,
        dialogue: Any = None,
        memory: Any = None,
        brain: Any = None,
        tools: Any = None,
        mcp_manager: Any = None,
        workspace_manager: Any = None,
        worker: Any = None,
        rsi_orchestrator: Any = None,
        rsi_deployer: Any = None,
        project_orchestrator: Any = None,
        max_load_errors: int = MAX_LOAD_ERRORS,
    ) -> None:
        self.bus = bus
        self.config_path = Path(config_path)
        self.plugins_root = Path(plugins_root)
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()
        self.state = state
        self.gate = gate
        self.dialogue = dialogue
        self.memory = memory
        self.brain = brain
        self.tools = tools
        self.mcp_manager = mcp_manager
        self.workspace_manager = workspace_manager
        self.worker = worker
        self.rsi_orchestrator = rsi_orchestrator
        self.rsi_deployer = rsi_deployer
        self.project_orchestrator = project_orchestrator
        self.max_load_errors: int = max(0, int(max_load_errors))
        self.loaded_plugins: dict[str, _LoadedPlugin] = {}
        self.start_order: list[str] = []
        self.stop_order: list[str] = []
        self.load_errors: list[str] = []
        self._preloaded_config = global_config is not None
        self.global_config: dict[str, Any] = (
            dict(global_config) if global_config is not None else self._load_config()
        )
        self._config_mtime_ns: int | None = self._stat_config_mtime_ns()

    def _stat_config_mtime_ns(self) -> int | None:
        try:
            return self.config_path.stat().st_mtime_ns if self.config_path.is_file() else None
        except OSError:
            return None

    def _record_load_error(self, message: str) -> None:
        cleaned = str(message).strip()
        if not cleaned or cleaned in self.load_errors:
            return
        if len(self.load_errors) >= self.max_load_errors:
            return
        self.load_errors.append(cleaned)

    def _load_config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            logger.warning("Config file %s not found; using empty defaults", self.config_path)
            return {}
        try:
            with self.config_path.open("rb") as fh:
                data = tomllib.load(fh)
        except (tomllib.TOMLDecodeError, OSError) as exc:
            msg = f"Failed parsing config {self.config_path}: {exc}"
            self._record_load_error(msg)
            logger.exception(msg)
            return {}
        if not isinstance(data, dict):
            msg = f"Invalid config structure in {self.config_path}: expected table"
            self._record_load_error(msg)
            logger.error(msg)
            return {}
        return data

    def _plugin_config(self, kind: PluginKind, name: str) -> dict[str, Any]:
        section_name = f"{kind}s"
        section = self.global_config.get(section_name, {})
        if isinstance(section, dict):
            cfg = section.get(name, {})
            if isinstance(cfg, dict):
                return dict(cfg)
        return {}

    def _import_module(self, kind_dir: str, file_path: Path) -> Any:
        module_name = f"_df_plugins_{kind_dir}_{file_path.stem}"
        workspace_root = self.plugins_root.parent
        try:
            rel = file_path.resolve().relative_to(workspace_root.resolve())
            if rel.parts[0] == "plugins":
                module_name = ".".join(rel.with_suffix("").parts)
        except ValueError:
            pass

        spec = importlib.util.spec_from_file_location(module_name, file_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create module spec for {file_path}")
        module = importlib.util.module_from_spec(spec)
        had_prev = module_name in sys.modules
        prev_module = sys.modules.get(module_name)
        sub_prefix = f"{module_name}."
        existing_submodules = {name for name in sys.modules if name.startswith(sub_prefix)}
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if had_prev:
                if sys.modules.get(module_name) is module:
                    sys.modules[module_name] = prev_module
            else:
                if sys.modules.get(module_name) is module:
                    sys.modules.pop(module_name, None)
            for name in list(sys.modules):
                if name.startswith(sub_prefix) and name not in existing_submodules:
                    sys.modules.pop(name, None)
            raise
        return module

    def _discover_specs(self, kind: PluginKind, kind_dir: str) -> list[PluginSpec]:
        directory = self.plugins_root / kind_dir
        if not directory.is_dir():
            return []

        found: list[PluginSpec] = []
        for file_path in sorted(directory.glob("*.py")):
            if file_path.name.startswith("_"):
                continue
            try:
                module = self._import_module(kind_dir, file_path)
            except Exception as exc:
                msg = f"Failed importing {file_path}: {exc}"
                self._record_load_error(msg)
                logger.exception(msg)
                continue

            try:
                members = inspect.getmembers(module)
            except Exception as exc:
                msg = f"Failed inspecting {file_path}: {exc}"
                self._record_load_error(msg)
                logger.exception(msg)
                continue

            for _, obj in members:
                plugin_spec = getattr(obj, "_plugin_spec", None)
                if isinstance(plugin_spec, PluginSpec) and plugin_spec.kind == kind:
                    found.append(plugin_spec)
        return found

    async def _cleanup_entry(self, key: str, entry: _LoadedPlugin) -> None:
        for unsub in list(entry.unsubscribers):
            try:
                unsub()
            except Exception:
                logger.exception("Error unsubscribing '%s'", key)
        entry.unsubscribers.clear()

        tasks = list(entry.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        entry.tasks.clear()

        if entry.instance is not None:
            try:
                stop_fn = getattr(entry.instance, "stop", None)
                if callable(stop_fn):
                    res = stop_fn()
                    if inspect.isawaitable(res):
                        await res
            except Exception:
                logger.exception("Error stopping plugin '%s'", key)

    async def _start_spec(self, spec: PluginSpec) -> tuple[str, _LoadedPlugin] | None:
        cfg = self._plugin_config(spec.kind, spec.name)
        if not cfg.get("enabled", True):
            logger.info("Skipping disabled %s plugin '%s'", spec.kind, spec.name)
            return None

        key = f"{spec.kind}.{spec.name}"
        if key in self.loaded_plugins:
            logger.warning("Duplicate plugin '%s' ignored", key)
            return None

        ctx = PluginContext(
            bus=self.bus,
            config=cfg,
            global_config=self.global_config,
            stop_event=self.stop_event,
            logger=logging.getLogger(f"plugins.{spec.kind}s.{spec.name}"),
            state=self.state,
            gate=self.gate,
            dialogue=self.dialogue,
            memory=self.memory,
            brain=self.brain,
            tools=self.tools,
            mcp_manager=self.mcp_manager,
            workspace_manager=self.workspace_manager,
            worker=self.worker,
            rsi_orchestrator=self.rsi_orchestrator,
            rsi_deployer=self.rsi_deployer,
            project_orchestrator=self.project_orchestrator,
            loaded_plugins=self.loaded_plugins,
            load_errors=self.load_errors,
        )
        entry = _LoadedPlugin(spec=spec)

        try:
            if inspect.isclass(spec.target):
                instance = spec.target()
                entry.instance = instance
                start_fn = getattr(instance, "start", None)
                if callable(start_fn):
                    res = start_fn(ctx)
                    if inspect.isawaitable(res):
                        await res
                for pattern in spec.subscribes:
                    handler = getattr(instance, "on_event", None) or getattr(instance, "handle", None)
                    if callable(handler):
                        unsub = self.bus.subscribe(
                            pattern,
                            handler,
                            priority=spec.priority,
                            name=key,
                        )
                        entry.unsubscribers.append(unsub)
            elif callable(spec.target):
                fn = spec.target
                if spec.subscribes:
                    param_count = len(inspect.signature(fn).parameters)

                    async def _dispatch(event: Event, _fn: Any = fn, _ctx: PluginContext = ctx) -> Any:
                        if param_count >= 2:
                            res = _fn(event, _ctx)
                        else:
                            res = _fn(event)
                        if inspect.isawaitable(res):
                            return await res
                        return res

                    for pattern in spec.subscribes:
                        entry.unsubscribers.append(
                            self.bus.subscribe(pattern, _dispatch, priority=spec.priority, name=key)
                        )
                else:
                    async def _run_bg(_fn: Any = fn, _ctx: PluginContext = ctx) -> None:
                        try:
                            res = _fn(_ctx)
                            if inspect.isawaitable(res):
                                await res
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception("Background plugin function '%s' crashed", key)

                    task = asyncio.create_task(_run_bg(), name=f"plugin:{key}")
                    entry.tasks.append(task)
            else:
                raise TypeError(f"Unsupported plugin target for {key}: {spec.target!r}")
        except asyncio.CancelledError:
            await self._cleanup_entry(key, entry)
            raise
        except Exception as exc:
            await self._cleanup_entry(key, entry)
            msg = f"Failed starting {key}: {exc}"
            self._record_load_error(msg)
            logger.exception(msg)
            return None

        return key, entry

    async def start_all(self) -> list[str]:
        """Discover and start enabled plugins concurrently per tier: reactions -> rules -> senses."""
        cur_mtime = self._stat_config_mtime_ns()
        if not self._preloaded_config and (cur_mtime != self._config_mtime_ns or not self.global_config):
            self.global_config = self._load_config()
            self._config_mtime_ns = cur_mtime

        for kind, kind_dir, _ in _KIND_DIR_MAP:
            specs = self._discover_specs(kind, kind_dir)
            if not specs:
                continue
            unique_specs: list[PluginSpec] = []
            seen_keys: set[str] = set()
            for spec in specs:
                k = f"{spec.kind}.{spec.name}"
                if k in self.loaded_plugins or k in seen_keys:
                    logger.warning("Duplicate plugin '%s' ignored", k)
                    continue
                seen_keys.add(k)
                unique_specs.append(spec)
            if not unique_specs:
                continue
            results = await asyncio.gather(*(self._start_spec(sp) for sp in unique_specs))
            for item in results:
                if item is None:
                    continue
                key, entry = item
                self.loaded_plugins[key] = entry
                self.start_order.append(key)
                logger.info("Started %s plugin '%s'", entry.spec.kind, entry.spec.name)
        return list(self.start_order)

    async def stop_all(self) -> None:
        """Stop all loaded plugins in reverse order: senses -> rules -> reactions."""
        self.stop_order.clear()
        for key in reversed(list(self.start_order)):
            entry = self.loaded_plugins.get(key)
            if entry is None:
                continue

            await self._cleanup_entry(key, entry)

            self.stop_order.append(key)
            logger.info("Stopped %s plugin '%s'", entry.spec.kind, entry.spec.name)

        self.loaded_plugins.clear()
        self.start_order.clear()
        self.load_errors.clear()
