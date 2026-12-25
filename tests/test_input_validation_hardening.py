from __future__ import annotations

import io
import json
import math
from pathlib import Path
from typing import Any

import pytest

from core.indexer import KnowledgeIndexer
from core.memory import HashingEmbedder
from core.recall import TemporalRecallEngine, register_recall_tools
from core.remote_bridge import RemoteBridgeEngine, generate_pairing_qr_svg, register_remote_tools
from core.skills import SkillManager, register_skill_tools
from core.snapshots import CheckpointManager, register_snapshot_tools
from core.tools.rag_tools import register_rag_tools
from core.tools.registry import ToolContext, ToolRegistry
from scripts import install_native_host, install_startup, native_host_shim


# ---------------------------------------------------------------------------
# 1. core/skills.py
# ---------------------------------------------------------------------------


def test_skills_lookup_delete_and_edit_never_alias_literal_skill(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    created = mgr.create_skill(
        name="skill",
        description="Real skill literally named skill",
        instructions="Keep me safe.",
        triggers=["literal"],
    )
    assert created["slug"] == "skill"

    for bad_slug in ("", "   ", "!!!", None, 123):
        assert mgr.read_skill(bad_slug) is None  # type: ignore[arg-type]
        assert mgr.delete_skill(bad_slug) is False  # type: ignore[arg-type]
        with pytest.raises(KeyError):
            mgr.edit_skill(bad_slug, description="mutated")  # type: ignore[arg-type]

    # Original skill remains intact
    still_there = mgr.read_skill("skill")
    assert still_there is not None
    assert still_there["description"] == "Real skill literally named skill"


def test_skills_create_match_and_summary_validation(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    for bad_name in (None, "", "   ", 42, ["bad"]):
        with pytest.raises(ValueError):
            mgr.create_skill(name=bad_name, description="d", instructions="i")  # type: ignore[arg-type]

    for bad_triggers in ("deploy", b"deploy", 123, [123]):
        with pytest.raises(ValueError):
            mgr.create_skill(name="Valid", description="d", instructions="i", triggers=bad_triggers)  # type: ignore[arg-type]

    for bad_override in ("", "   ", "!!!", 123):
        with pytest.raises(ValueError):
            mgr.create_skill(name="Valid", description="d", instructions="i", slug_override=bad_override)  # type: ignore[arg-type]

    mgr.create_skill(name="Alpha", description="d", instructions="i", triggers=["alpha"])
    mgr.create_skill(name="Beta", description="d", instructions="i", triggers=["beta"])

    assert mgr.match_triggered_skills("alpha beta", max_matches=0) == []
    assert mgr.match_triggered_skills(None, max_matches=2) == []  # type: ignore[arg-type]
    assert mgr.match_triggered_skills("   ", max_matches=2) == []
    for bad_limit in (-1, True, None, "2", 1.5):
        with pytest.raises(ValueError):
            mgr.match_triggered_skills("alpha", max_matches=bad_limit)  # type: ignore[arg-type]

    assert mgr.build_prompt_summary(max_items=0) == ""
    for bad_max in (-1, True, "2", 1.5):
        with pytest.raises(ValueError):
            mgr.build_prompt_summary(max_items=bad_max)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        register_skill_tools(None)  # type: ignore[arg-type]


async def test_skills_tool_handlers_validate_args(tmp_path: Path) -> None:
    mgr = SkillManager(root_dir=tmp_path / "skills")
    reg = ToolRegistry()
    register_skill_tools(reg)
    ctx = ToolContext(skill_manager=mgr)

    for bad_name in (None, "", "   ", 123):
        res = await reg.execute("skill_create", {"name": bad_name, "description": "", "instructions": ""}, ctx)
        assert not res.ok
        assert json.loads(res.output)["ok"] is False

    res_trig = await reg.execute(
        "skill_create",
        {"name": "BadTrig", "description": "", "instructions": "", "triggers": "not-a-list"},
        ctx,
    )
    assert not res_trig.ok
    assert "triggers" in json.loads(res_trig.output)["error"].lower()

    for bad_slug in (None, "", "   ", 99):
        r_read = await reg.execute("skill_read", {"slug": bad_slug}, ctx)
        assert not r_read.ok
        assert json.loads(r_read.output)["ok"] is False
        r_del = await reg.execute("skill_delete", {"slug": bad_slug}, ctx)
        assert not r_del.ok
        assert json.loads(r_del.output)["ok"] is False

    r_edit = await reg.execute("skill_manage", {"action": "edit", "slug": "alpha", "triggers": "bad"}, ctx)
    assert not r_edit.ok
    assert "triggers" in json.loads(r_edit.output)["error"].lower()


# ---------------------------------------------------------------------------
# 2. core/recall.py
# ---------------------------------------------------------------------------


def test_recall_engine_input_validation(tmp_path: Path) -> None:
    for bad_db in (None, "", "   ", True, 123, "bad\x00path.db"):
        with pytest.raises(ValueError):
            TemporalRecallEngine(bad_db)  # type: ignore[arg-type]

    eng = TemporalRecallEngine(tmp_path / "recall_val.db")
    try:
        with pytest.raises(ValueError):
            eng.record_snapshot("note", "")

        for bad_win in (math.nan, math.inf, -1.0, True, "5", None):
            with pytest.raises(ValueError):
                eng.record_snapshot("note", "hello", dedup_window_s=bad_win)  # type: ignore[arg-type]

        for bad_clip in (None, "", "   ", 123):
            with pytest.raises(ValueError):
                eng.record_clipboard(bad_clip)  # type: ignore[arg-type]

        for bad_limit in (0, -1, True, None, "5", 1.5):
            with pytest.raises(ValueError):
                eng.search("hello", limit=bad_limit)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                eng.get_timeline(limit=bad_limit)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                eng.get_clipboard_history(limit=bad_limit)  # type: ignore[arg-type]

        for bad_hours in (math.inf, math.nan, -1.0, True, "24", 1e12):
            with pytest.raises(ValueError):
                eng.search("hello", since_hours=bad_hours)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                eng.get_timeline(since_hours=bad_hours)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                eng.summarize_activity(hours=bad_hours)  # type: ignore[arg-type]

        with pytest.raises(ValueError):
            eng.summarize_activity(hours=0.0)

        for bad_days in (math.inf, math.nan, -1.0, True, "30", None, 1e9):
            with pytest.raises(ValueError):
                eng.prune_older_than(days=bad_days)  # type: ignore[arg-type]

        with pytest.raises(ValueError):
            eng.search(123)  # type: ignore[arg-type]

        with pytest.raises(ValueError):
            register_recall_tools(None, eng)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            register_recall_tools(ToolRegistry(), None)  # type: ignore[arg-type]
    finally:
        eng.close()


async def test_recall_tools_return_structured_json_errors(tmp_path: Path) -> None:
    eng = TemporalRecallEngine(tmp_path / "recall_tools_val.db")
    reg = ToolRegistry()
    register_recall_tools(reg, eng)
    ctx = ToolContext()
    try:
        for bad_q in ("", "   ", None, 123):
            res = await reg.execute("recall_search", {"query": bad_q}, ctx)
            assert not res.ok
            payload = json.loads(res.output)
            assert payload["ok"] is False
            assert "query" in payload["error"].lower()

        for bad_since in (math.inf, math.nan, -1, True, "bad"):
            r_s = await reg.execute("recall_search", {"query": "hi", "since_hours": bad_since}, ctx)
            assert not r_s.ok
            assert json.loads(r_s.output)["ok"] is False
            r_t = await reg.execute("recall_timeline", {"since_hours": bad_since}, ctx)
            assert not r_t.ok
            assert json.loads(r_t.output)["ok"] is False

        for bad_lim in (0, -1, True, "bad"):
            r_s = await reg.execute("recall_search", {"query": "hi", "limit": bad_lim}, ctx)
            assert not r_s.ok
            assert json.loads(r_s.output)["ok"] is False
            r_t = await reg.execute("recall_timeline", {"limit": bad_lim}, ctx)
            assert not r_t.ok
            assert json.loads(r_t.output)["ok"] is False
            r_c = await reg.execute("recall_clipboard", {"limit": bad_lim}, ctx)
            assert not r_c.ok
            assert json.loads(r_c.output)["ok"] is False
    finally:
        eng.close()


# ---------------------------------------------------------------------------
# 3. core/snapshots.py
# ---------------------------------------------------------------------------


def test_snapshots_validation_and_traversal_guard(tmp_path: Path) -> None:
    for bad_store in (None, "", "   ", True, 123, "bad\x00dir"):
        with pytest.raises(ValueError):
            CheckpointManager(store_dir=bad_store)  # type: ignore[arg-type]

    mgr = CheckpointManager(store_dir=tmp_path / "cp_store")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("X = 1\n", encoding="utf-8")

    for bad_ws in (None, "", "   ", True, "bad\x00ws"):
        res = mgr.create_checkpoint(bad_ws)  # type: ignore[arg-type]
        assert res["ok"] is False

    assert mgr.create_checkpoint(ws, files="app.py")["ok"] is False  # type: ignore[arg-type]
    assert mgr.create_checkpoint(ws, files=[])["ok"] is False
    assert mgr.create_checkpoint(ws, files=[None])["ok"] is False  # type: ignore[list-item]
    assert mgr.create_checkpoint(ws, files=[""])["ok"] is False

    for bad_limit in (0, -1, True, None, "5"):
        with pytest.raises(ValueError):
            mgr.list_checkpoints(limit=bad_limit)  # type: ignore[arg-type]

    for bad_id in (None, "", "   ", 123):
        assert mgr.diff_checkpoint(bad_id)["ok"] is False  # type: ignore[arg-type]
        assert mgr.restore_checkpoint(bad_id)["ok"] is False  # type: ignore[arg-type]
        assert mgr.delete_checkpoint(bad_id) is False  # type: ignore[arg-type]

    for bad_chars in (0, -10, True, None, "100"):
        with pytest.raises(ValueError):
            mgr.diff_checkpoint("cp_missing", max_diff_chars=bad_chars)  # type: ignore[arg-type]

    # Tampered traversal entry in index JSON must not write outside workspace
    created = mgr.create_checkpoint(ws, label="safe")
    assert created["ok"] is True
    cp_id = created["checkpoint"]["id"]
    escape_file = tmp_path / "escaped.txt"
    index_data = json.loads((tmp_path / "cp_store" / "index.json").read_text(encoding="utf-8"))
    app_sha = index_data["checkpoints"][cp_id]["files"]["app.py"]["sha256"]
    index_data["checkpoints"][cp_id]["files"]["../escaped.txt"] = {"sha256": app_sha, "size": 6}
    (tmp_path / "cp_store" / "index.json").write_text(json.dumps(index_data), encoding="utf-8")

    restored = mgr.restore_checkpoint(cp_id, create_safety_backup=False)
    assert restored["ok"] is True
    assert not escape_file.exists()
    assert "../escaped.txt" not in restored["restored_files"]


async def test_snapshot_tool_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        register_snapshot_tools(None)  # type: ignore[arg-type]

    mgr = CheckpointManager(store_dir=tmp_path / "cp_tools")
    reg = ToolRegistry()
    register_snapshot_tools(reg, mgr)
    ctx = ToolContext(active_workspace_path=str(tmp_path))

    r_files = await reg.execute("checkpoint_manage", {"action": "create", "files": "app.py"}, ctx)
    assert not r_files.ok
    assert json.loads(r_files.output)["ok"] is False

    for bad_lim in (0, -2, True, "3"):
        r_lim = await reg.execute("checkpoint_manage", {"action": "list", "limit": bad_lim}, ctx)
        assert not r_lim.ok
        assert json.loads(r_lim.output)["ok"] is False

    for action in ("diff", "restore", "delete"):
        r_miss = await reg.execute("checkpoint_manage", {"action": action, "checkpoint_id": "   "}, ctx)
        assert not r_miss.ok
        assert json.loads(r_miss.output)["ok"] is False


# ---------------------------------------------------------------------------
# 4. core/remote_bridge.py
# ---------------------------------------------------------------------------


def test_remote_bridge_sync_validation(tmp_path: Path) -> None:
    for bad_url in (None, "", "   ", 123):
        with pytest.raises(ValueError):
            generate_pairing_qr_svg(bad_url)  # type: ignore[arg-type]

    for bad_size in (20, 178, True, None, "21", 21.5):
        with pytest.raises(ValueError):
            generate_pairing_qr_svg("http://127.0.0.1:8768/mobile", size=bad_size)  # type: ignore[arg-type]

    for bad_cfg in (None, "", "   ", True, "bad\x00cfg.json"):
        with pytest.raises(ValueError):
            RemoteBridgeEngine(config_path=bad_cfg)  # type: ignore[arg-type]

    eng = RemoteBridgeEngine(config_path=tmp_path / "remote.json")

    for bad_tok in (None, "", "   ", 123):
        assert eng.verify_token(bad_tok) is False  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        eng.configure(telegram_allowed_chat_ids="12345")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        eng.configure(telegram_allowed_chat_ids=12345)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        eng.configure(discord_webhook_url="file:///etc/passwd")
    with pytest.raises(ValueError):
        eng.configure(discord_webhook_url="javascript:alert(1)")
    with pytest.raises(ValueError):
        eng.configure(enabled="false")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        eng.configure(telegram_bot_token="123:abc\r\nX-Test: 1")

    for bad_port in (0, -1, 65536, True, None, "8768"):
        with pytest.raises(ValueError):
            eng.get_remote_info(port=bad_port)  # type: ignore[arg-type]

    for bad_cb in (None, "not_callable", 42):
        with pytest.raises(ValueError):
            eng.start_telegram_polling(bad_cb)  # type: ignore[arg-type]

    for bad_interval in (math.nan, math.inf, 0.0, -1.0, True, None, "2.0"):
        with pytest.raises(ValueError):
            eng.start_telegram_polling(lambda _m: None, interval_s=bad_interval)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        register_remote_tools(None, eng)  # type: ignore[arg-type]


async def test_remote_bridge_async_and_tool_validation(tmp_path: Path) -> None:
    eng = RemoteBridgeEngine(config_path=tmp_path / "remote_async.json")
    eng.configure(
        telegram_bot_token="12345:FAKE_TOKEN",
        telegram_allowed_chat_ids=["111"],
        discord_webhook_url="https://discord.com/api/webhooks/1/fake",
    )

    for bad_chat in (None, "", "   ", True, 1.5):
        res = await eng.send_telegram_message(bad_chat, "hi")  # type: ignore[arg-type]
        assert res["ok"] is False

    for bad_text in (None, "", "   ", 123):
        res = await eng.send_telegram_message("111", bad_text)  # type: ignore[arg-type]
        assert res["ok"] is False

    assert (await eng.send_discord_alert("", ""))["ok"] is False
    assert (await eng.notify_all("", ""))["ok"] is False

    with pytest.raises(ValueError):
        await eng.poll_telegram_once(None)  # type: ignore[arg-type]

    reg = ToolRegistry()
    register_remote_tools(reg, eng)
    ctx = ToolContext()

    for bad_port in (0, 65536, True, "8768"):
        r_st = await reg.execute("remote_status", {"port": bad_port}, ctx)
        assert not r_st.ok
        assert json.loads(r_st.output)["ok"] is False


# ---------------------------------------------------------------------------
# 5. core/tools/rag_tools.py
# ---------------------------------------------------------------------------


async def test_rag_tools_validation_and_structured_errors(tmp_path: Path) -> None:
    idx = KnowledgeIndexer(tmp_path / "rag_val.db", embedder=HashingEmbedder(dim=64))
    try:
        with pytest.raises(ValueError):
            register_rag_tools(None, idx)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            register_rag_tools(ToolRegistry(), None)  # type: ignore[arg-type]

        reg = ToolRegistry()
        register_rag_tools(reg, idx)
        ctx = ToolContext()

        for bad_q in ("", "   ", None, 123):
            res = await reg.execute("knowledge_search", {"query": bad_q}, ctx)
            assert not res.ok
            payload = json.loads(res.output)
            assert payload["ok"] is False
            assert "query" in payload["error"].lower()

        for bad_k in (0, 26, True, "5"):
            res = await reg.execute("knowledge_search", {"query": "test", "top_k": bad_k}, ctx)
            assert not res.ok
            assert json.loads(res.output)["ok"] is False

        r_ws = await reg.execute("knowledge_manage", {"action": "index_workspace"}, ctx)
        assert not r_ws.ok
        assert json.loads(r_ws.output)["ok"] is False

        r_add = await reg.execute("knowledge_manage", {"action": "add_folder", "path": ""}, ctx)
        assert not r_add.ok
        assert json.loads(r_add.output)["ok"] is False

        r_missing_dir = await reg.execute(
            "knowledge_manage",
            {"action": "add_folder", "path": str(tmp_path / "does_not_exist")},
            ctx,
        )
        assert not r_missing_dir.ok
        assert json.loads(r_missing_dir.output)["ok"] is False

        r_rem = await reg.execute("knowledge_manage", {"action": "remove_folder", "path": ""}, ctx)
        assert not r_rem.ok
        assert json.loads(r_rem.output)["ok"] is False

        r_unk = await reg.execute("knowledge_manage", {"action": "bogus"}, ctx)
        assert not r_unk.ok
        assert json.loads(r_unk.output)["ok"] is False
    finally:
        idx.close()


# ---------------------------------------------------------------------------
# 6. scripts/native_host_shim.py
# ---------------------------------------------------------------------------


def test_native_host_shim_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for bad_payload in (None, [1, 2], "str", 42, {"x": math.nan}):
        with pytest.raises(ValueError):
            native_host_shim.encode_native_message(bad_payload)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        native_host_shim.read_native_message(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        native_host_shim.write_native_message(None, {"a": 1})  # type: ignore[arg-type]

    for bad_host in (None, "", "10.0.0.1", 123):
        with pytest.raises(ValueError):
            native_host_shim.LoopbackBridgeForwarder(host=bad_host)  # type: ignore[arg-type]

    for bad_port in (0, -1, 65536, True, None, "8766"):
        with pytest.raises(ValueError):
            native_host_shim.LoopbackBridgeForwarder(port=bad_port)  # type: ignore[arg-type]

    for bad_timeout in (0, -1, math.nan, math.inf, True, None, "1.5"):
        with pytest.raises(ValueError):
            native_host_shim.LoopbackBridgeForwarder(connect_timeout=bad_timeout)  # type: ignore[arg-type]

    fwd = native_host_shim.LoopbackBridgeForwarder(host="127.0.0.1", port=8766)
    for bad_ev in (None, [1], "oops"):
        with pytest.raises(ValueError):
            fwd.send_event(bad_ev)  # type: ignore[arg-type]

    for bad_t in (-1.0, math.nan, math.inf, True, "1"):
        with pytest.raises(ValueError):
            fwd.read_line(timeout_s=bad_t)  # type: ignore[arg-type]

    buf = io.BytesIO()
    with pytest.raises(ValueError):
        native_host_shim.run_shim(None, buf, fwd)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        native_host_shim.run_shim(buf, None, fwd)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        native_host_shim.run_shim(buf, buf, None)  # type: ignore[arg-type]

    monkeypatch.setenv("DESKTOP_FRIEND_BRIDGE_PORT", "")
    with pytest.raises(SystemExit) as exc_info:
        native_host_shim.main(["--port", "0"])
    assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# 7. scripts/install_native_host.py
# ---------------------------------------------------------------------------


def test_install_native_host_validation_no_side_effects(tmp_path: Path) -> None:
    valid_id = "a" * 32

    for bad_id in (None, 123, "", "short", "z" * 32):
        with pytest.raises(ValueError):
            install_native_host.validate_extension_id(bad_id)  # type: ignore[arg-type]

    for bad_wrap in (None, "", "   ", "bad\npath"):
        with pytest.raises(ValueError):
            install_native_host.build_native_host_manifest(
                wrapper_path=bad_wrap,  # type: ignore[arg-type]
                extension_ids=[valid_id],
            )

    for bad_ids in (None, valid_id, []):
        with pytest.raises(ValueError):
            install_native_host.build_native_host_manifest(
                wrapper_path=tmp_path / "host.bat",
                extension_ids=bad_ids,  # type: ignore[arg-type]
            )

    target_dir = tmp_path / "should_not_exist"
    with pytest.raises(ValueError):
        install_native_host.install_native_host(
            extension_ids=["invalid-id"],
            project_root=tmp_path,
            manifest_dir=target_dir,
        )
    assert not target_dir.exists()

    with pytest.raises(ValueError):
        install_native_host.install_native_host(
            extension_ids=[valid_id],
            project_root=None,  # type: ignore[arg-type]
            manifest_dir=target_dir,
        )
    with pytest.raises(ValueError):
        install_native_host.install_native_host(
            extension_ids=[valid_id],
            project_root=tmp_path,
            manifest_dir=target_dir,
            reg_set_fn="not-callable",  # type: ignore[arg-type]
        )
    assert not target_dir.exists()

    with pytest.raises(ValueError):
        install_native_host.uninstall_native_host(project_root="")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        install_native_host.uninstall_native_host(manifest_dir="")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        install_native_host.uninstall_native_host(reg_delete_fn=123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 8. scripts/install_startup.py
# ---------------------------------------------------------------------------


def test_install_startup_validation_no_side_effects(tmp_path: Path) -> None:
    valid_exe = tmp_path / "pythonw.exe"

    for bad_val in (None, "", "   ", "a\nb", "a\rb", "a\x00b", True, 123):
        with pytest.raises(ValueError):
            install_startup.build_vbs_launcher(bad_val, valid_exe)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            install_startup.build_vbs_launcher(tmp_path, bad_val)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            install_startup.build_vbs_launcher(tmp_path, valid_exe, entry_script=bad_val)  # type: ignore[arg-type]

    target_dir = tmp_path / "startup_should_not_exist"
    for bad_root in (None, ""):
        with pytest.raises(ValueError):
            install_startup.install_startup(project_root=bad_root, startup_dir=target_dir)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        install_startup.install_startup(project_root=tmp_path, startup_dir="")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        install_startup.install_startup(project_root=tmp_path, startup_dir=target_dir, pythonw_exe="")  # type: ignore[arg-type]
    assert not target_dir.exists()

    with pytest.raises(ValueError):
        install_startup.remove_startup(startup_dir="")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        install_startup.remove_startup(startup_dir=123)  # type: ignore[arg-type]
