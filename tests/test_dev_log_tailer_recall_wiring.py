from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from core.bus import Event, EventBus, Priority
from core.loader import PluginContext
from core.recall import TemporalRecallEngine, register_recall_tools
from core.synapses.dev_log_tailer_recall_synapse import (
    DEV_LOG_RECALL_TOPICS,
    format_dev_log_memory_entry,
    ingest_dev_log_event,
    register_dev_log_tailer_recall_hook,
)
from core.tools.registry import ToolRegistry
from plugins.senses.dev_log_tailer import DevLogTracebackTailerSense


def _make_engine(tmp_path: Path, bus: EventBus | None = None) -> TemporalRecallEngine:
    return TemporalRecallEngine(tmp_path / "recall.db", bus=bus, workspace_root=tmp_path)


def test_end_to_end_tailer_events_surface_in_recall(tmp_path: Path) -> None:
    async def _run() -> None:
        bus = EventBus()
        engine = _make_engine(tmp_path, bus=bus)
        registry = ToolRegistry()
        register_recall_tools(registry, engine)

        src_file = tmp_path / "src" / "db.py"
        src_file.parent.mkdir(parents=True, exist_ok=True)
        src_file.write_text("def fetch_rows():\n    raise RuntimeError('database pool exhausted')\n", encoding="utf-8")

        log_file = tmp_path / "app.log"
        log_file.write_text(
            "Traceback (most recent call last):\n"
            '  File "src/db.py", line 42, in fetch_rows\n'
            "RuntimeError: database pool exhausted\n",
            encoding="utf-8",
        )

        tailer = DevLogTracebackTailerSense(log_paths=[log_file], dedupe_window_s=60.0)
        ctx = PluginContext(
            bus=bus,
            config={},
            global_config={},
            stop_event=asyncio.Event(),
            logger=logging.getLogger("test.dev_log_tailer"),
        )
        await tailer.start(ctx)
        res = tailer.scan_once()
        assert res["ok"] is True
        assert len(res["crashes"]) == 1

        # Wait for EventBus tasks scheduled by emit_nowait to complete.
        await bus.drain()

        timeline = engine.get_timeline(kind="terminal", since_hours=1.0, limit=10)
        assert len(timeline) == 1
        snap = timeline[0]
        assert snap["app_name"] == "dev_log_tailer:python"
        assert "RuntimeError" in snap["window_title"]
        assert "database pool exhausted" in snap["content"]
        assert "src/db.py:42 in fetch_rows" in snap["content"]

        hits = engine.search("database pool exhausted", kind="terminal", since_hours=1.0)
        assert len(hits) == 1
        assert hits[0]["id"] == snap["id"]
        engine.close()

    asyncio.run(_run())


def test_secret_redaction_via_arena_secret_redactor(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    secrets = [
        "sk-proj-1234567890abcdefghijklmnop",
        "ghp_1234567890abcdef1234567890",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "supersecretpw",
        "my_secret_value_123",
    ]
    payload: dict[str, Any] = {
        "runtime": "python",
        "exception_type": "AuthError",
        "message": (
            f"failed key={secrets[0]} gh={secrets[1]} "
            f"Bearer {secrets[2]} postgres://admin:{secrets[3]}@db:5432/app "
            f"API_KEY={secrets[4]}"
        ),
        "top_frame": "src/auth.py:19 in login",
        "log_path": str(tmp_path / "auth.log"),
        "occurrences": 2,
        "fingerprint": "abc123def456",
        "snippet": f"API_KEY={secrets[4]}\nAuthorization: Bearer {secrets[2]}",
    }
    snap = ingest_dev_log_event(engine, payload, topic="sense.dev_log.traceback")
    assert snap is not None
    combined = f"{snap['window_title']}\n{snap['url']}\n{snap['content']}"
    for secret in secrets:
        assert secret not in combined
    assert "[REDACTED:" in combined
    engine.close()


def test_edit_thrash_event_ingested_and_searchable(tmp_path: Path) -> None:
    async def _run() -> None:
        (tmp_path / "core").mkdir(parents=True, exist_ok=True)
        (tmp_path / "core" / "recall.py").write_text("# stub\n", encoding="utf-8")
        bus = EventBus()
        engine = _make_engine(tmp_path, bus=bus)
        register_recall_tools(ToolRegistry(), engine)

        await bus.publish(
            Event(
                topic="sense.dev_log.edit_thrash",
                payload={
                    "file_path": "core/recall.py",
                    "edit_count": 7,
                    "window_s": 120,
                    "summary": "repeated edits around fts5 query quoting",
                },
                source="dev_log_tailer",
                priority=Priority.NORMAL,
            )
        )
        await bus.drain()

        hits = engine.search("edit_thrash fts5", kind="terminal", since_hours=1.0)
        assert len(hits) == 1
        assert "edit_thrash (7x)" in hits[0]["window_title"]
        assert "core/recall.py" in hits[0]["content"]
        assert "window_s=120" in hits[0]["content"]
        engine.close()

    asyncio.run(_run())


def test_blocked_secret_paths_are_dropped(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    for bad_path in (".env", "project/.env.local", "config/credentials.json", "keys/id_rsa"):
        entry = format_dev_log_memory_entry(
            {
                "exception_type": "ValueError",
                "message": "oops",
                "log_path": bad_path,
            }
        )
        assert entry is None
        assert ingest_dev_log_event(engine, {"exception_type": "ValueError", "log_path": bad_path}) is None
    assert engine.get_timeline(kind="terminal", since_hours=1.0, limit=10) == []
    engine.close()


def test_idempotent_registration_and_distinct_inputs(tmp_path: Path) -> None:
    async def _run() -> None:
        bus = EventBus()
        engine = _make_engine(tmp_path)
        registry = ToolRegistry()

        # Registered before bus attachment
        r0 = register_dev_log_tailer_recall_hook(engine)
        assert r0["attached"] is False
        assert r0["topics"] == list(DEV_LOG_RECALL_TOPICS)

        # Late attach + repeated register_recall_tools must stay idempotent
        engine.attach_bus(bus)
        register_recall_tools(registry, engine)
        register_recall_tools(registry, engine)
        r_dup = register_dev_log_tailer_recall_hook(engine, bus=bus)
        assert r_dup["attached"] is True
        assert r_dup["unsubscribers"] == []

        await bus.publish(
            Event(
                topic="sense.dev_log.traceback",
                payload={
                    "runtime": "python",
                    "exception_type": "KeyError",
                    "message": "missing user_id",
                    "top_frame": "api/users.py:12 in get_user",
                    "log_path": str(tmp_path / "api.log"),
                },
                source="dev_log_tailer",
            )
        )
        await bus.publish(
            Event(
                topic="sense.dev_log.traceback",
                payload={
                    "runtime": "node",
                    "exception_type": "TypeError",
                    "message": "cannot read properties of null",
                    "top_frame": "web/app.tsx:88 in render",
                    "log_path": str(tmp_path / "web.log"),
                },
                source="dev_log_tailer",
            )
        )
        await bus.drain()

        items = engine.get_timeline(kind="terminal", since_hours=1.0, limit=10)
        assert len(items) == 2
        apps = {item["app_name"] for item in items}
        assert apps == {"dev_log_tailer:python", "dev_log_tailer:node"}
        engine.close()

    asyncio.run(_run())
