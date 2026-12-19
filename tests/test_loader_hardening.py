from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.loader import MAX_LOAD_ERRORS, PluginLoader, _LoadedPlugin, reaction, rule


def _make_plugin_dirs(tmp_path: Path) -> Path:
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "reactions").mkdir(parents=True, exist_ok=True)
    (plugins_dir / "rules").mkdir(parents=True, exist_ok=True)
    (plugins_dir / "senses").mkdir(parents=True, exist_ok=True)
    return plugins_dir


# ---------------------------------------------------------------------------
# 1. Config parsing fault isolation
# ---------------------------------------------------------------------------


async def test_malformed_plugins_toml_falls_back_to_empty_config(tmp_path: Path) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    (plugins_dir / "reactions" / "rx_toml_ok.py").write_text(
        """
from core.loader import reaction

@reaction("rx_toml_ok")
class RxTomlOk:
    async def start(self, ctx):
        self.cfg = ctx.config
        self.global_cfg = ctx.global_config
""",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("[reactions.rx_toml_ok\nenabled = [broken\n", encoding="utf-8")

    bus = EventBus()
    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)
    assert loader.global_config == {}
    assert len(loader.load_errors) == 1
    assert "Failed parsing config" in loader.load_errors[0]

    started = await loader.start_all()
    assert started == ["reaction.rx_toml_ok"]
    assert loader.global_config == {}
    # Calling _load_config again in start_all() must not duplicate the parse error
    assert len(loader.load_errors) == 1

    inst = loader.loaded_plugins["reaction.rx_toml_ok"].instance
    assert inst.cfg == {}
    assert inst.global_cfg == {}

    await loader.stop_all()


async def test_unreadable_config_path_falls_back_to_empty_config(tmp_path: Path) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_dir = tmp_path / "config_is_a_directory"
    cfg_dir.mkdir()

    bus = EventBus()
    loader = PluginLoader(bus=bus, config_path=cfg_dir, plugins_root=plugins_dir)
    assert loader.global_config == {}
    assert len(loader.load_errors) == 1
    assert "Failed parsing config" in loader.load_errors[0]


# ---------------------------------------------------------------------------
# 2. Partial import sys.modules cleanup
# ---------------------------------------------------------------------------


async def test_failed_import_purges_partial_module_and_submodules_from_sys_modules(
    tmp_path: Path,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    (plugins_dir / "senses" / "sense_partial_boom.py").write_text(
        """
import sys
import types

PARTIAL_STATE = "created_before_crash"
sys.modules[f"{__name__}.ephemeral_sub"] = types.ModuleType(f"{__name__}.ephemeral_sub")
raise RuntimeError("boom during module execution")
""",
        encoding="utf-8",
    )
    (plugins_dir / "senses" / "sense_healthy_after_boom.py").write_text(
        """
from core.loader import sense

@sense("sense_healthy_after_boom")
class HealthyAfterBoom:
    async def start(self, ctx):
        self.started = True
""",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    bus = EventBus()
    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)
    started = await loader.start_all()

    assert started == ["sense.sense_healthy_after_boom"]
    assert len(loader.load_errors) == 1
    assert "sense_partial_boom.py" in loader.load_errors[0]

    leaked = [name for name in sys.modules if "sense_partial_boom" in name]
    assert leaked == []

    await loader.stop_all()


def test_failed_reimport_restores_previous_sys_modules_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    bad_file = plugins_dir / "rules" / "rule_restore_prev.py"
    bad_file.write_text("raise ValueError('bad reload')\n", encoding="utf-8")

    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    mod_name = "plugins.rules.rule_restore_prev"
    sentinel = types.ModuleType(mod_name)
    monkeypatch.setitem(sys.modules, mod_name, sentinel)

    loader = PluginLoader(bus=EventBus(), config_path=cfg_path, plugins_root=plugins_dir)
    with pytest.raises(ValueError, match="bad reload"):
        loader._import_module("rules", bad_file)

    assert sys.modules.get(mod_name) is sentinel


# ---------------------------------------------------------------------------
# 3. load_errors deduplication and capping
# ---------------------------------------------------------------------------


async def test_load_errors_deduped_and_capped(tmp_path: Path) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    (plugins_dir / "reactions" / "rx_live_ref.py").write_text(
        """
from core.loader import reaction

@reaction("rx_live_ref")
class RxLiveRef:
    async def start(self, ctx):
        self.ctx = ctx
""",
        encoding="utf-8",
    )
    (plugins_dir / "senses" / "sense_dup_fail.py").write_text(
        "raise RuntimeError('same failure')\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("[invalid\n", encoding="utf-8")

    bus = EventBus()
    loader = PluginLoader(
        bus=bus,
        config_path=cfg_path,
        plugins_root=plugins_dir,
        max_load_errors=3,
    )
    await loader.start_all()
    rx_ctx = loader.loaded_plugins["reaction.rx_live_ref"].instance.ctx
    assert rx_ctx.load_errors is loader.load_errors

    # Repeat start_all: same config + import failures must not duplicate
    count_after_first = len(loader.load_errors)
    assert count_after_first == 2
    await loader.start_all()
    assert len(loader.load_errors) == count_after_first

    # Blank / duplicate / overflow errors
    loader._record_load_error("   ")
    loader._record_load_error(loader.load_errors[0])
    loader._record_load_error("extra error 3")
    loader._record_load_error("extra error 4 should be dropped")
    assert len(loader.load_errors) == 3
    assert "extra error 3" in loader.load_errors
    assert "extra error 4 should be dropped" not in loader.load_errors
    assert rx_ctx.load_errors is loader.load_errors

    await loader.stop_all()


def test_load_errors_respects_default_max_cap(tmp_path: Path) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    loader = PluginLoader(bus=EventBus(), config_path=cfg_path, plugins_root=plugins_dir)
    for i in range(MAX_LOAD_ERRORS + 25):
        loader._record_load_error(f"distinct error #{i}")
        loader._record_load_error(f"distinct error #{i}")

    assert len(loader.load_errors) == MAX_LOAD_ERRORS
    assert len(set(loader.load_errors)) == MAX_LOAD_ERRORS


# ---------------------------------------------------------------------------
# 4. Start-failure rollback: stop partial instances, unsub, await cancelled tasks
# ---------------------------------------------------------------------------


async def test_start_failure_stops_partially_started_async_and_sync_instances(
    tmp_path: Path,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    events: list[str] = []

    @rule("partial_async")
    class PartialAsync:
        async def start(self, ctx: Any) -> None:
            events.append("async:start")
            raise RuntimeError("async start boom")

        async def stop(self) -> None:
            events.append("async:stop")

    @rule("partial_sync")
    class PartialSync:
        def start(self, ctx: Any) -> None:
            events.append("sync:start")
            raise RuntimeError("sync start boom")

        def stop(self) -> None:
            events.append("sync:stop")

    loader = PluginLoader(bus=EventBus(), config_path=cfg_path, plugins_root=plugins_dir)
    await loader._start_spec(PartialAsync._plugin_spec)
    await loader._start_spec(PartialSync._plugin_spec)

    assert events == ["async:start", "async:stop", "sync:start", "sync:stop"]
    assert loader.loaded_plugins == {}
    assert loader.start_order == []
    assert len(loader.load_errors) == 2


async def test_start_failure_during_subscription_rolls_back_instance_and_unsubscribers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    bus = EventBus()
    calls: list[str] = []

    @rule("sub_rollback", subscribes=("topic.one", "topic.two"))
    class SubRollback:
        async def start(self, ctx: Any) -> None:
            calls.append("start")

        async def on_event(self, event: Event) -> None:
            calls.append(f"event:{event.topic}")

        async def stop(self) -> None:
            calls.append("stop")

    real_subscribe = bus.subscribe
    sub_count = 0

    def flaky_subscribe(*args: Any, **kwargs: Any) -> Any:
        nonlocal sub_count
        sub_count += 1
        if sub_count == 2:
            raise RuntimeError("subscribe failed on second topic")
        return real_subscribe(*args, **kwargs)

    monkeypatch.setattr(bus, "subscribe", flaky_subscribe)

    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)
    await loader._start_spec(SubRollback._plugin_spec)

    # First subscription must have been unsubscribed and instance stopped
    await bus.publish(Event(topic="topic.one"))
    await bus.drain()

    assert calls == ["start", "stop"]
    assert "rule.sub_rollback" not in loader.loaded_plugins
    assert loader.start_order == []
    assert len(loader.load_errors) == 1
    assert "subscribe failed on second topic" in loader.load_errors[0]


async def test_start_failure_tolerates_broken_unsub_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    bus = EventBus()
    stop_attempted = False

    @reaction("broken_cleanup", subscribes=("a", "b"))
    class BrokenCleanup:
        async def start(self, ctx: Any) -> None:
            return None

        async def on_event(self, event: Event) -> None:
            return None

        async def stop(self) -> None:
            nonlocal stop_attempted
            stop_attempted = True
            raise RuntimeError("stop also failed")

    sub_count = 0

    def flaky_subscribe(*args: Any, **kwargs: Any) -> Any:
        nonlocal sub_count
        sub_count += 1
        if sub_count == 1:
            def broken_unsub() -> None:
                raise RuntimeError("unsub failed")

            return broken_unsub
        raise RuntimeError("second subscribe failed")

    monkeypatch.setattr(bus, "subscribe", flaky_subscribe)

    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)
    await loader._start_spec(BrokenCleanup._plugin_spec)

    assert stop_attempted is True
    assert loader.loaded_plugins == {}
    assert len(loader.load_errors) == 1


async def test_start_failure_cancels_and_awaits_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    task_started = asyncio.Event()
    task_cleaned_up = False
    created_tasks: list[asyncio.Task[Any]] = []

    async def bg_worker() -> None:
        nonlocal task_cleaned_up
        task_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            task_cleaned_up = True

    @rule("task_rollback")
    class TaskRollback:
        async def start(self, ctx: Any) -> None:
            await task_started.wait()
            raise RuntimeError("fail after task attached")

    loader = PluginLoader(bus=EventBus(), config_path=cfg_path, plugins_root=plugins_dir)

    orig_loaded_plugin = _LoadedPlugin

    def patched_loaded_plugin(*args: Any, **kwargs: Any) -> _LoadedPlugin:
        entry = orig_loaded_plugin(*args, **kwargs)
        t = asyncio.create_task(bg_worker())
        created_tasks.append(t)
        entry.tasks.append(t)
        return entry

    monkeypatch.setattr("core.loader._LoadedPlugin", patched_loaded_plugin)

    await loader._start_spec(TaskRollback._plugin_spec)

    assert len(created_tasks) == 1
    task = created_tasks[0]
    # Cancelled task must already be awaited and finished when _start_spec returns
    assert task.done()
    assert task.cancelled()
    assert task_cleaned_up is True
    assert len(loader.load_errors) == 1


async def test_start_spec_cancelled_error_cleans_up_and_reraises(tmp_path: Path) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    stopped = False

    @rule("cancel_during_start")
    class CancelDuringStart:
        async def start(self, ctx: Any) -> None:
            raise asyncio.CancelledError()

        async def stop(self) -> None:
            nonlocal stopped
            stopped = True

    loader = PluginLoader(bus=EventBus(), config_path=cfg_path, plugins_root=plugins_dir)
    with pytest.raises(asyncio.CancelledError):
        await loader._start_spec(CancelDuringStart._plugin_spec)

    assert stopped is True
    assert loader.loaded_plugins == {}
    assert loader.start_order == []


# ---------------------------------------------------------------------------
# 5. stop_all state reset and clean restart
# ---------------------------------------------------------------------------


async def test_stop_all_clears_start_order_and_load_errors_and_supports_restart(
    tmp_path: Path,
) -> None:
    plugins_dir = _make_plugin_dirs(tmp_path)
    (plugins_dir / "reactions" / "rx_reset.py").write_text(
        """
from core.loader import reaction

@reaction("rx_reset")
class RxReset:
    async def start(self, ctx):
        self.ctx = ctx
    async def stop(self):
        pass
""",
        encoding="utf-8",
    )
    (plugins_dir / "senses" / "sense_reset.py").write_text(
        """
from core.loader import sense

@sense("sense_reset")
class SenseReset:
    async def start(self, ctx):
        pass
    async def stop(self):
        pass
""",
        encoding="utf-8",
    )
    broken_file = plugins_dir / "rules" / "rule_temp_broken.py"
    broken_file.write_text("raise RuntimeError('temporary error')\n", encoding="utf-8")

    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text("", encoding="utf-8")

    bus = EventBus()
    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)

    started = await loader.start_all()
    assert started == ["reaction.rx_reset", "sense.sense_reset"]
    assert loader.start_order == ["reaction.rx_reset", "sense.sense_reset"]
    assert len(loader.load_errors) == 1

    rx_ctx = loader.loaded_plugins["reaction.rx_reset"].instance.ctx
    errors_ref = loader.load_errors
    assert rx_ctx.load_errors is errors_ref

    await loader.stop_all()

    assert loader.stop_order == ["sense.sense_reset", "reaction.rx_reset"]
    assert loader.loaded_plugins == {}
    assert loader.start_order == []
    assert loader.load_errors == []
    # In-place clear preserves shared reference
    assert loader.load_errors is errors_ref
    assert rx_ctx.load_errors == []

    # Remove broken plugin and restart cleanly without duplicate start_order or stale errors
    broken_file.unlink()
    restarted = await loader.start_all()
    assert restarted == ["reaction.rx_reset", "sense.sense_reset"]
    assert loader.start_order == ["reaction.rx_reset", "sense.sense_reset"]
    assert loader.load_errors == []

    await loader.stop_all()
    assert loader.stop_order == ["sense.sense_reset", "reaction.rx_reset"]
    assert loader.start_order == []
    assert loader.load_errors == []
