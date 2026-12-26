from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from core.bus import Event, EventBus
from core.foresight import ForesightEngine, register_foresight_tools
from core.loader import PluginContext
from core.recall import TemporalRecallEngine
from core.tools.registry import ToolContext, ToolRegistry
from plugins.senses.semantic_clipboard import (
    ForesightClipboardAdapter,
    SemanticClipboardSense,
    classify_clipboard_snippet,
    is_sensitive_window,
    redact_clipboard_secrets,
)


def test_secret_redaction_strips_keys_tokens_and_env_secrets() -> None:
    secrets = [
        "sk-proj-1234567890abcdefghij",
        "nvapi-ABCDEF1234567890abcdef",
        "ghp_1234567890abcdef1234567890",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "supersecret_bearer_token_99",
        "pg_super_secret_pw",
        "env_openai_secret_val",
        "PRIVATE_PEM_BODY_DATA",
    ]
    raw = (
        "Traceback (most recent call last):\n"
        '  File "app/client.py", line 42, in call_api\n'
        f"RuntimeError: auth failed key={secrets[0]} nv={secrets[1]} gh={secrets[2]} aws={secrets[3]}\n"
        f"Authorization: Bearer {secrets[5]}\n"
        f"jwt={secrets[4]}\n"
        f"postgres://admin:{secrets[6]}@db.internal:5432/prod\n"
        f"OPENAI_API_KEY={secrets[7]}\n"
        f"-----BEGIN RSA PRIVATE KEY-----\n{secrets[8]}\n-----END RSA PRIVATE KEY-----\n"
    )
    redacted, kinds = redact_clipboard_secrets(raw)
    assert redacted
    for kind in ("private_key", "jwt", "bearer_token", "api_key", "url_credentials", "env_secret"):
        assert kind in kinds
    for secret in secrets:
        assert secret not in redacted

    sig = classify_clipboard_snippet(raw)
    assert sig["skipped"] is False
    assert sig["category"] == "traceback"
    assert sig["redacted"] is True
    serialized = json.dumps(sig)
    for secret in secrets:
        assert secret not in serialized


def test_ignores_password_managers_and_private_browsing() -> None:
    pm_cases = [
        ("Vault — 1Password", "1Password.exe"),
        ("Bitwarden - My Vault", "chrome.exe"),
        ("passwords.kdbx - KeePassXC", "keepassxc.exe"),
        ("LastPass Vault", "msedge.exe"),
        ("Dashlane", "Dashlane.exe"),
    ]
    for title, app in pm_cases:
        blocked, reason = is_sensitive_window(title, app)
        assert blocked is True
        assert reason == "password_manager"
        sig = classify_clipboard_snippet(
            "Traceback (most recent call last):\nValueError: boom",
            window_title=title,
            app_name=app,
        )
        assert sig["skipped"] is True
        assert sig["category"] == "ignored"
        assert sig["skip_reason"] == "password_manager"
        assert sig["snippet"] == ""

    private_cases = [
        ("Docs - InPrivate — Microsoft Edge", "msedge.exe"),
        ("New Tab - Incognito", "chrome.exe"),
        ("Private Browsing — Mozilla Firefox", "firefox.exe"),
        ("Tor Browser", "firefox.exe"),
    ]
    for title, app in private_cases:
        blocked, reason = is_sensitive_window(title, app)
        assert blocked is True
        assert reason == "private_browsing"
        sig = classify_clipboard_snippet(
            "https://docs.python.org/3/library/sqlite3.html",
            window_title=title,
            app_name=app,
        )
        assert sig["skipped"] is True
        assert sig["category"] == "ignored"
        assert sig["skip_reason"] == "private_browsing"


def test_classifies_tracebacks_sql_errors_json_and_urls() -> None:
    py_tb = (
        "Traceback (most recent call last):\n"
        '  File "src/worker.py", line 19, in run\n'
        "KeyError: 'session_id'\n"
    )
    r_py = classify_clipboard_snippet(py_tb)
    assert r_py["category"] == "traceback"
    assert r_py["metadata"]["runtime"] == "python"
    assert r_py["metadata"]["exception_type"] == "KeyError"

    node_tb = (
        "TypeError: Cannot read properties of undefined (reading 'id')\n"
        "    at loadUser (/app/src/users.ts:27:11)\n"
    )
    r_node = classify_clipboard_snippet(node_tb)
    assert r_node["category"] == "traceback"
    assert r_node["metadata"]["runtime"] == "node"
    assert r_node["metadata"]["exception_type"] == "TypeError"

    sqlite_err = "sqlite3.OperationalError: no such column: users.deleted_at"
    r_sql = classify_clipboard_snippet(sqlite_err)
    assert r_sql["category"] == "sql_error"
    assert r_sql["metadata"]["engine"] == "sqlite"

    pg_err = 'ERROR:  relation "invoices" does not exist\nSQLSTATE[42P01]'
    r_pg = classify_clipboard_snippet(pg_err)
    assert r_pg["category"] == "sql_error"
    assert r_pg["metadata"]["engine"] == "postgres"

    json_secret = "sk-proj-secretjsonvalue123456"
    json_blob = json.dumps({"service": "billing", "api_key": json_secret, "retries": 3})
    r_json = classify_clipboard_snippet(json_blob)
    assert r_json["category"] == "json_blob"
    assert r_json["redacted"] is True
    assert r_json["metadata"]["root_type"] == "object"
    assert json_secret not in json.dumps(r_json)

    url_secret = "tok_very_secret_query_param"
    doc_url = f"https://fastapi.tiangolo.com/advanced/events/?token={url_secret}&tab=lifespan"
    r_url = classify_clipboard_snippet(doc_url)
    assert r_url["category"] == "doc_url"
    assert r_url["redacted"] is True
    assert r_url["metadata"]["is_doc_domain"] is True
    assert url_secret not in json.dumps(r_url)

    # Plain prose / bare secret is never emitted
    assert classify_clipboard_snippet("hello world")["skipped"] is True
    assert classify_clipboard_snippet("just_a_random_note")["category"] == "unclassified"


async def test_sense_lifecycle_window_guard_and_dedupe() -> None:
    spec = getattr(SemanticClipboardSense, "_plugin_spec", None)
    assert spec is not None
    assert spec.kind == "sense"
    assert spec.name == "semantic_clipboard"

    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    emitted: list[Event] = []
    bus.subscribe("sense.clipboard.classified", lambda ev: emitted.append(ev))

    now = [10.0]
    sense_inst = SemanticClipboardSense(
        dedupe_window_s=60.0,
        clock=lambda: now[0],
        clipboard_reader=lambda: '{"status": "ok", "count": 2}',
    )
    ctx = PluginContext(
        bus=bus,
        config={"dedupe_window_s": 60.0},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.semantic_clipboard"),
    )
    await sense_inst.start(ctx)
    try:
        # Password manager foreground blocks subsequent clipboard event
        bus.emit_nowait(
            Event(
                topic="sense.window.changed",
                payload={"window_title": "1Password - Vault", "app_name": "1Password.exe"},
                source="win32_window",
            )
        )
        await bus.drain()
        bus.emit_nowait(
            Event(
                topic="sense.clipboard.changed",
                payload={"text": "sqlite3.OperationalError: no such table: secrets"},
                source="os",
            )
        )
        await bus.drain()
        assert emitted == []
        assert sense_inst.last_signal is None

        # Normal IDE window allows classification & deduplication
        bus.emit_nowait(
            Event(
                topic="sense.window.changed",
                payload={"window_title": "app.py - Visual Studio Code", "app_name": "Code.exe"},
                source="win32_window",
            )
        )
        await bus.drain()
        res1 = sense_inst.capture_live()
        res2 = sense_inst.capture_live()
        await bus.drain()
        assert res1["category"] == "json_blob"
        assert res2.get("deduped") is True
        assert len(emitted) == 1

        now[0] += 61.0
        res3 = sense_inst.capture_live()
        await bus.drain()
        assert res3.get("deduped") is None
        assert len(emitted) == 2
    finally:
        await sense_inst.stop()
        await bus.shutdown()


async def test_foresight_predict_surfaces_clipboard_candidates_and_redacts(tmp_path: Path) -> None:
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())
    foresight = ForesightEngine(tmp_path / "foresight.db", bus=bus)
    sense_inst = SemanticClipboardSense()
    ctx = PluginContext(
        bus=bus,
        config={},
        global_config={},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.foresight_clipboard"),
    )
    await sense_inst.start(ctx)
    recall = TemporalRecallEngine(tmp_path / "recall.db")

    try:
        # 1. Direct clipboard_text hook with secret redaction
        secret = "sk-proj-DO_NOT_LEAK_1234567890"
        res_direct = foresight.predict(
            tmp_path,
            clipboard_text=f"sqlite3.OperationalError: no such table: api_keys ({secret})",
            limit=6,
        )
        kinds_direct = [p["action_kind"] for p in res_direct["predictions"]]
        assert "debug_clipboard_sql_error" in kinds_direct
        assert "clipboard" in res_direct["signals_detected"]
        assert res_direct["clipboard_signal"]["redacted"] is True
        assert secret not in json.dumps(res_direct)

        # 2. Live EventBus producer path (SemanticClipboardSense -> ForesightEngine)
        tb = (
            "Traceback (most recent call last):\n"
            '  File "app/main.py", line 12, in start\n'
            "ValueError: bad config\n"
        )
        sense_inst.ingest(tb, window_title="Code.exe", app_name="Code.exe")
        await bus.drain()
        res_bus = foresight.predict(tmp_path, limit=6)
        assert res_bus["predictions"][0]["action_kind"] == "debug_clipboard_traceback"
        assert "clipboard" in res_bus["signals_detected"]

        # 3. RecallEngine clipboard fallback when no bus/direct signal is cached
        foresight2 = ForesightEngine(tmp_path / "foresight2.db")
        try:
            recall.record_clipboard(
                "https://docs.pydantic.dev/latest/concepts/models/",
                app_name="chrome.exe",
                window_title="Models - Pydantic",
            )
            res_recall = foresight2.predict(tmp_path, recall_engine=recall, limit=6)
            assert any(p["action_kind"] == "integrate_clipboard_doc_url" for p in res_recall["predictions"])
            assert "clipboard" in res_recall["signals_detected"]

            # 4. Sensitive window title blocks clipboard candidate
            res_blocked = foresight2.predict(
                tmp_path,
                clipboard_text="sqlite3.OperationalError: no such table: vaults",
                clipboard_window_title="Bitwarden - Incognito",
                clipboard_app_name="chrome.exe",
                limit=6,
            )
            assert "clipboard" not in res_blocked["signals_detected"]
            assert not any("clipboard" in p["action_kind"] for p in res_blocked["predictions"])
        finally:
            foresight2.close()
    finally:
        await sense_inst.stop()
        foresight.close()
        recall.close()
        await bus.shutdown()


async def test_adapter_injection_and_foresight_predict_tool_forwarding(tmp_path: Path) -> None:
    adapter = ForesightClipboardAdapter(
        sense=SemanticClipboardSense(
            clipboard_reader=lambda: "sqlite3.OperationalError: no such table: sessions"
        )
    )
    eng = ForesightEngine(tmp_path / "injected.db", clipboard_adapter=adapter)
    reg = ToolRegistry()
    register_foresight_tools(reg, eng)
    try:
        res_live = eng.predict(tmp_path, read_clipboard=True, limit=6)
        assert any(p["action_kind"] == "debug_clipboard_sql_error" for p in res_live["predictions"])

        tool = reg.get("foresight_predict")
        assert tool is not None
        out = await tool.handler(
            {
                "workspace": str(tmp_path),
                "clipboard_text": "https://docs.python.org/3/library/sqlite3.html",
                "clipboard_window_title": "Code.exe",
            },
            ToolContext(),
        )
        data = json.loads(out.output)
        assert data["ok"] is True
        assert any(p["action_kind"] == "integrate_clipboard_doc_url" for p in data["predictions"])

        blocked = await tool.handler(
            {
                "workspace": str(tmp_path),
                "clipboard_text": "sqlite3.OperationalError: no such table: secrets",
                "clipboard_window_title": "1Password - Vault",
            },
            ToolContext(),
        )
        blocked_data = json.loads(blocked.output)
        assert "clipboard" not in blocked_data["signals_detected"]
    finally:
        eng.close()
