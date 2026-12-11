from __future__ import annotations

import asyncio
from pathlib import Path

from core.bus import Event, EventBus
from core.loader import PluginLoader


async def test_loader_discovery_order_and_config(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "reactions").mkdir(parents=True)
    (plugins_dir / "rules").mkdir(parents=True)
    (plugins_dir / "senses").mkdir(parents=True)

    # Helper module prefixed with _ must be skipped
    (plugins_dir / "senses" / "_helper.py").write_text("raise RuntimeError('should not import')\n", encoding="utf-8")

    (plugins_dir / "reactions" / "rx_ok.py").write_text(
        """
from core.loader import reaction

ORDER = []

@reaction("rx_ok")
class RxOk:
    async def start(self, ctx):
        self.cfg = ctx.config
        ORDER.append("start:rx_ok")
    async def stop(self):
        ORDER.append("stop:rx_ok")
""",
        encoding="utf-8",
    )

    (plugins_dir / "rules" / "rule_fn.py").write_text(
        """
from core.loader import rule

SEEN = []

@rule("rule_fn", subscribes=("sense.ping",))
async def on_ping(event, ctx):
    SEEN.append((event.topic, ctx.config.get("tag")))
""",
        encoding="utf-8",
    )

    (plugins_dir / "senses" / "sense_ok.py").write_text(
        """
from core.loader import sense

@sense("sense_ok")
class SenseOk:
    async def start(self, ctx):
        self.ctx = ctx
    async def stop(self):
        pass
""",
        encoding="utf-8",
    )

    (plugins_dir / "senses" / "sense_disabled.py").write_text(
        """
from core.loader import sense

@sense("sense_disabled")
class SenseDisabled:
    async def start(self, ctx):
        raise AssertionError("disabled plugin must not start")
""",
        encoding="utf-8",
    )

    # Broken plugin must be isolated without blocking healthy ones
    (plugins_dir / "senses" / "sense_broken_import.py").write_text(
        "raise ImportError('broken plugin')\n",
        encoding="utf-8",
    )

    (plugins_dir / "rules" / "rule_broken_start.py").write_text(
        """
from core.loader import rule

@rule("rule_broken_start")
class BrokenStart:
    async def start(self, ctx):
        raise RuntimeError("start failure")
""",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text(
        """
[reactions.rx_ok]
enabled = true
port = 9999

[rules.rule_fn]
enabled = true
tag = "abc"

[senses.sense_disabled]
enabled = false
""",
        encoding="utf-8",
    )

    bus = EventBus()
    loader = PluginLoader(bus=bus, config_path=cfg_path, plugins_root=plugins_dir)
    started = await loader.start_all()

    assert started == ["reaction.rx_ok", "rule.rule_fn", "sense.sense_ok"]
    assert len(loader.load_errors) == 2

    rx_entry = loader.loaded_plugins["reaction.rx_ok"]
    assert rx_entry.instance.cfg["port"] == 9999

    await bus.publish(Event(topic="sense.ping"))
    await bus.drain()

    import sys

    rule_mod = [m for name, m in sys.modules.items() if name.endswith("rule_fn")][0]
    assert rule_mod.SEEN == [("sense.ping", "abc")]

    await loader.stop_all()
    assert loader.stop_order == ["sense.sense_ok", "rule.rule_fn", "reaction.rx_ok"]
