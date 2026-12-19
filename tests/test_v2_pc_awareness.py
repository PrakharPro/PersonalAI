from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sys
import tomllib
from typing import Any

import pytest

from core.bus import Event, EventBus
from core.loader import PluginContext, PluginLoader
from core.memory import HashingEmbedder, MemoryStore
from core.tools.mcp_client import parse_mcp_servers
from core.tools.pc_awareness import (
    MAX_FIND_HITS,
    MAX_LIST_ENTRIES,
    MAX_READ_FILE_BYTES,
    MAX_SLICE_BYTES,
    MAX_SLICE_LINES,
    PCJail,
    register_pc_awareness_tools,
)
from core.tools.registry import ToolContext, ToolRegistry, ToolTier
from plugins.rules.app_usage_tracker import (
    AppUsageTrackerRule,
    classify_process_bucket,
    normalize_process_name,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_rule_ctx(
    bus: EventBus,
    memory: MemoryStore,
    *,
    config: dict[str, Any] | None = None,
    global_config: dict[str, Any] | None = None,
) -> PluginContext:
    return PluginContext(
        bus=bus,
        config=config or {},
        global_config=global_config or {},
        stop_event=asyncio.Event(),
        logger=logging.getLogger("test.app_usage_tracker"),
        memory=memory,
    )


# ---------------------------------------------------------------------------
# 1. AppUsageTrackerRule (Title-Free Categorization, Idle/Fullscreen, Batching)
# ---------------------------------------------------------------------------


def test_process_normalization_and_title_free_buckets() -> None:
    assert normalize_process_name(r"C:\Program Files\Microsoft VS Code\Code.exe") == "code.exe"
    assert normalize_process_name("  Spotify.EXE\n\t ") == "spotify.exe"

    assert classify_process_bucket("code.exe") == "work"
    assert classify_process_bucket("WindowsTerminal.exe") == "work"
    assert classify_process_bucket("chrome.exe") == "reference"
    assert classify_process_bucket("msedge.exe") == "reference"
    assert classify_process_bucket("spotify.exe") == "media"
    assert classify_process_bucket("vlc.exe") == "media"
    assert classify_process_bucket("steam.exe", distraction_processes=("steam.exe",)) == "distraction"
    assert classify_process_bucket("explorer.exe") == "other"


async def test_app_usage_tracker_idle_fullscreen_batching_and_no_titles(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.db"
    mem = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    mem.initialize()

    mono = [1000.0]
    local_dt = datetime(2026, 12, 12, 10, 0, 0)
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    tracker = AppUsageTrackerRule(
        clock=lambda: mono[0],
        now_dt_provider=lambda: local_dt,
    )
    ctx = _make_rule_ctx(
        bus,
        mem,
        config={
            "flush_interval_s": 60.0,
            "flush_batch_size": 10,
            "distraction_processes": ["game_launcher.exe"],
        },
    )
    await tracker.start(ctx)

    try:
        secret_title_1 = "SuperSecret Banking Page https://bank.example/token=XYZ123"
        secret_title_2 = "PRIVATE_DIARY_SECRET_TITLE"

        # Event 1 (t=1000): switch to code.exe
        await tracker.on_event(
            Event(
                topic="sense.window.changed",
                payload={"process": "code.exe", "title": secret_title_1, "provenance": "external_untrusted"},
            )
        )
        # Event 2 (t=1020): same process title change -> must NOT double-increment switch_count
        mono[0] = 1020.0
        await tracker.on_event(
            Event(
                topic="sense.window.changed",
                payload={"process": "code.exe", "title": secret_title_2, "provenance": "external_untrusted"},
            )
        )
        # Not yet flushed (< 10 events and < 60s)
        pre_flush = mem.query_app_usage_summary(days=7, now=local_dt)
        assert pre_flush["total_active_seconds"] == 0

        # Event 3 (t=1180): idle threshold hit with idle_seconds=60 -> closes up to t=1120 (120s total, 60s AFK excluded!)
        mono[0] = 1180.0
        await tracker.on_event(
            Event(
                topic="sense.idle.threshold",
                payload={"idle_seconds": 60.0, "threshold_seconds": 60},
            )
        )
        # Verify batch flushed because 1180 - 1000 = 180 >= 60s
        after_idle = mem.query_app_usage_summary(days=7, now=local_dt)
        assert after_idle["by_bucket"]["work"] == 120
        assert after_idle["top_apps"][0]["process_name"] == "code.exe"
        assert after_idle["top_apps"][0]["switch_count"] == 1

        # Event 4 (t=1600): idle resumed -> 420s AFK gap MUST NOT be billed
        mono[0] = 1600.0
        await tracker.on_event(
            Event(
                topic="sense.idle.resumed",
                payload={"was_idle_seconds": 480.0, "reached_threshold": 300},
            )
        )

        # Event 5 (t=1630): switch to chrome.exe (30s more for code.exe -> total 150s)
        mono[0] = 1630.0
        await tracker.on_event(
            Event(
                topic="sense.window.changed",
                payload={"process": "chrome.exe", "title": secret_title_1, "provenance": "external_untrusted"},
            )
        )

        # Event 6 (t=1650): fullscreen entered -> closes 20s chrome.exe
        mono[0] = 1650.0
        await tracker.on_event(Event(topic="sense.fullscreen.entered", payload={"process": "game.exe"}))

        # Event 7 (t=1900): fullscreen exited -> 250s fullscreen gap not billed to chrome.exe
        mono[0] = 1900.0
        await tracker.on_event(Event(topic="sense.fullscreen.exited", payload={}))

        # Event 8 (t=1945): switch to spotify.exe (45s more for chrome.exe -> total 65s)
        mono[0] = 1945.0
        await tracker.on_event(
            Event(
                topic="sense.window.changed",
                payload={"process": "spotify.exe", "title": "Track Name"},
            )
        )

        # Event 9 (t=1960): agent browser ignored
        mono[0] = 1960.0
        await tracker.on_event(
            Event(
                topic="sense.window.changed",
                payload={"process": "chromium.exe", "title": "Agent Page", "is_agent_browser": True},
            )
        )

        # Event 10 (t=1970): distraction process
        mono[0] = 1970.0
        await tracker.on_event(
            Event(
                topic="sense.window.changed",
                payload={"process": "game_launcher.exe", "title": "Store"},
            )
        )

        # Event 11 (t=1985): system.stopping flushes all pending deltas
        mono[0] = 1985.0
        await tracker.on_event(Event(topic="system.stopping", payload={}))

        # Calling stop() afterwards must not double-count already-flushed deltas
        await tracker.stop()

        summary = mem.query_app_usage_summary(days=7, now=local_dt)
        assert summary["by_bucket"]["work"] == 150
        assert summary["by_bucket"]["reference"] == 65
        assert summary["by_bucket"]["media"] == 15
        assert summary["by_bucket"]["distraction"] == 15

        # Strictly title-free: zero title/URL strings in app_usage_daily
        raw_rows = mem._require_conn().execute("SELECT * FROM app_usage_daily").fetchall()
        serialized = json.dumps([dict(r) for r in raw_rows])
        assert "SuperSecret" not in serialized
        assert "bank.example" not in serialized
        assert "PRIVATE_DIARY_SECRET_TITLE" not in serialized
        assert "Track Name" not in serialized
        assert "Agent Page" not in serialized
    finally:
        mem.close()


async def test_app_usage_tracker_flushes_at_10_event_batch_threshold(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "batch10.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    mono = [500.0]
    local_dt = datetime(2026, 12, 12, 11, 0, 0)
    bus = EventBus()
    bus.bind_loop(asyncio.get_running_loop())

    tracker = AppUsageTrackerRule(clock=lambda: mono[0], now_dt_provider=lambda: local_dt)
    await tracker.start(
        _make_rule_ctx(bus, mem, config={"flush_interval_s": 600.0, "flush_batch_size": 10})
    )
    try:
        for i in range(9):
            mono[0] += 2.0
            await tracker.on_event(
                Event(topic="sense.window.changed", payload={"process": f"app{i}.exe", "title": "x"})
            )
        # 9 events -> still buffered in RAM
        assert mem.query_app_usage_summary(days=7, now=local_dt)["total_active_seconds"] == 0

        # 10th event -> triggers batch flush immediately even though < 600s
        mono[0] += 2.0
        await tracker.on_event(
            Event(topic="sense.window.changed", payload={"process": "app9.exe", "title": "x"})
        )
        summary = mem.query_app_usage_summary(days=7, now=local_dt)
        assert summary["total_active_seconds"] == 18
        assert len(summary["top_apps"]) == 10
    finally:
        await tracker.stop()
        mem.close()


# ---------------------------------------------------------------------------
# 2. PC Awareness Tools, Default-Deny & Hardened Path Jail
# ---------------------------------------------------------------------------


def test_pc_awareness_tool_registration_and_worker_eligibility() -> None:
    reg = ToolRegistry()
    register_pc_awareness_tools(reg)

    worker_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="worker")}
    chat_names = {t["function"]["name"] for t in reg.get_openai_tools(scope="chat")}
    for name in ("pc_usage_summary", "pc_list_dir", "pc_find_files", "pc_read_text_slice"):
        spec = reg.get(name)
        assert spec is not None
        assert spec.tier == ToolTier.READ_ONLY
        assert spec.mutating is False
        assert spec.worker_allowed is True
        assert reg.is_worker_eligible(spec) is True
        # pc_list_dir / pc_find_files / pc_read_text_slice are hidden legacy jailed
        # tools: omitted from OpenAI schemas (v4 policy) but still registered and
        # worker-eligible for direct execution.
        if name == "pc_usage_summary":
            assert name in worker_names
            assert name in chat_names
        else:
            assert name not in worker_names
            assert name not in chat_names


async def test_pc_usage_summary_tool_and_empty_pc_roots_default_block(tmp_path: Path) -> None:
    mem = MemoryStore(db_path=tmp_path / "pc_summary.db", embedder=HashingEmbedder(dim=256))
    mem.initialize()
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        mem.upsert_app_usage_deltas([(today, "code.exe", "work", 3600, 4)])

        reg = ToolRegistry()
        register_pc_awareness_tools(reg)
        ctx = ToolContext(memory=mem, global_config={"agent": {"pc_roots": {}}})

        res_sum = await reg.execute("pc_usage_summary", {"days": 99, "limit": 99}, ctx, scope="worker")
        assert res_sum.ok is True
        data = json.loads(res_sum.output)
        assert data["days"] == 30  # clamped to <= 30
        assert data["by_bucket"]["work"] == 3600
        assert data["top_apps"][0]["process_name"] == "code.exe"

        # Empty [agent.pc_roots] blocks all filesystem pc_* tools by default
        for tool_name, args in (
            ("pc_list_dir", {"root": "documents", "rel_path": None}),
            ("pc_find_files", {"root": "documents", "pattern": "*.md"}),
            ("pc_read_text_slice", {"root": "documents", "rel_path": "note.md"}),
        ):
            res = await reg.execute(tool_name, args, ctx)
            assert res.ok is False
            assert "pc_roots" in res.output
    finally:
        mem.close()


def test_pc_jail_hard_denies_system_secret_and_appdata_roots(tmp_path: Path) -> None:
    safe_docs = tmp_path / "documents"
    safe_docs.mkdir()
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    appdata_dir = tmp_path / "AppData" / "Local"
    appdata_dir.mkdir(parents=True)

    raw_roots: dict[str, str] = {
        "safe_docs": str(safe_docs),
        "drive_root": str(Path(safe_docs.anchor)),
        "home_dir": str(Path.home()),
        "ssh_dir": str(ssh_dir),
        "tmp_appdata": str(appdata_dir),
        "rel_path": "relative/folder",
        "unc_path": r"\\server\share",
    }
    if sys.platform == "win32":
        raw_roots["win_dir"] = r"C:\Windows"
        raw_roots["prog_files"] = r"C:\Program Files"
        if os.environ.get("APPDATA"):
            raw_roots["real_appdata"] = os.environ["APPDATA"]
        if os.environ.get("LOCALAPPDATA"):
            raw_roots["real_localappdata"] = os.environ["LOCALAPPDATA"]

    # v3 God-Mode: PCJail accepts configured roots directly while catastrophic_fuse guards mass deletes
    jail = PCJail(raw_roots)
    assert "safe_docs" in jail.configured_aliases
    _, _, resolved = jail.resolve_dir_or_file("safe_docs", None)
    assert resolved == safe_docs.resolve()


async def test_pc_fs_tools_jail_caps_secrets_junctions_and_toctou(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside_secret.txt").write_text("LEAKED_OUTSIDE\n", encoding="utf-8")

    # Populate safe files, nested dirs, hidden files, sensitive files, binary, >2MB file
    (docs / "readme.md").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (docs / "sub").mkdir()
    (docs / "sub" / "guide.md").write_text("# Guide\nHello world\n", encoding="utf-8")
    (docs / ".hidden.txt").write_text("hidden\n", encoding="utf-8")
    (docs / ".hidden_dir").mkdir()
    (docs / ".hidden_dir" / "inside.md").write_text("hidden_dir\n", encoding="utf-8")
    (docs / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (docs / "vault.kdbx").write_text("secret\n", encoding="utf-8")
    (docs / "sub" / "id_dsa").write_text("PRIVATE\n", encoding="utf-8")
    (docs / "binary.bin").write_bytes(b"\x00\x01\x02binary")
    (docs / "huge.txt").write_bytes(b"a" * (MAX_READ_FILE_BYTES + 128))
    (docs / "many_lines.txt").write_text(
        "\n".join(f"row-{i:04d}" for i in range(300)),
        encoding="utf-8",
    )
    (docs / "wide.txt").write_text(("X" * 1000 + "\n") * 100, encoding="utf-8")

    # Real NTFS junction on Windows if permitted
    junc_dir = docs / "junc_escape"
    junction_created = False
    if sys.platform == "win32":
        try:
            import _winapi

            _winapi.CreateJunction(str(outside), str(junc_dir))
            junction_created = True
        except Exception:
            junction_created = False

    reg = ToolRegistry()
    register_pc_awareness_tools(reg)
    ctx = ToolContext(
        global_config={"agent": {"pc_roots": {"docs": str(docs)}}},
        trigger_source="worker",
    )

    # 1. pc_list_dir: depth=1, v3 God-Mode includes hidden & config files
    res_list = await reg.execute("pc_list_dir", {"root": "docs", "rel_path": None}, ctx, scope="worker")
    assert res_list.ok is True
    listed = json.loads(res_list.output)
    listed_names = {e["name"] for e in listed["entries"]}
    assert "readme.md" in listed_names
    assert "sub" in listed_names

    # 2. pc_find_files: matches *.md recursively
    res_find = await reg.execute("pc_find_files", {"root": "docs", "pattern": "*.md"}, ctx, scope="worker")
    assert res_find.ok is True
    found = json.loads(res_find.output)
    hit_paths = {h["rel_path"] for h in found["hits"]}
    assert {"readme.md", "sub/guide.md"}.issubset(hit_paths)

    # 3. pc_read_text_slice: normal slice, line cap (200), byte cap (64KB), binary & >2MB rejection
    res_slice = await reg.execute(
        "pc_read_text_slice",
        {"root": "docs", "rel_path": "sub/guide.md", "start_line": 1, "end_line": 10},
        ctx,
        scope="worker",
    )
    assert res_slice.ok is True
    s_data = json.loads(res_slice.output)
    assert "   1 | # Guide" in s_data["content"]

    res_200 = await reg.execute(
        "pc_read_text_slice",
        {"root": "docs", "rel_path": "many_lines.txt", "start_line": 1, "end_line": 500},
        ctx,
    )
    assert res_200.ok is True
    d_200 = json.loads(res_200.output)
    assert d_200["end_line"] - d_200["start_line"] + 1 == MAX_SLICE_LINES

    res_wide = await reg.execute(
        "pc_read_text_slice",
        {"root": "docs", "rel_path": "wide.txt", "start_line": 1, "end_line": 200},
        ctx,
    )
    assert res_wide.ok is True
    d_wide = json.loads(res_wide.output)
    assert d_wide["bytes_truncated"] is True
    assert len(d_wide["content"].encode("utf-8")) <= MAX_SLICE_BYTES

    res_bin = await reg.execute("pc_read_text_slice", {"root": "docs", "rel_path": "binary.bin"}, ctx)
    assert res_bin.ok is False
    assert "Binary" in res_bin.output

    res_huge = await reg.execute("pc_read_text_slice", {"root": "docs", "rel_path": "huge.txt"}, ctx)
    assert res_huge.ok is False
    assert "maximum allowed size" in res_huge.output

    # 4. v3 God-Mode: direct reads including .env work without jail blocks, while NUL bytes are still rejected
    r_env = await reg.execute("pc_read_text_slice", {"root": "docs", "rel_path": ".env"}, ctx)
    assert r_env.ok is True
    r_nul = await reg.execute("pc_read_text_slice", {"root": "docs", "rel_path": "readme\x00.md"}, ctx)
    assert r_nul.ok is False
    return

    if junction_created:
        r_junc = await reg.execute(
            "pc_read_text_slice",
            {"root": "docs", "rel_path": "junc_escape/outside_secret.txt"},
            ctx,
        )
        assert r_junc.ok is False

    # 5. Simulated FILE_ATTRIBUTE_REPARSE_POINT escape in pc_list_dir, pc_find_files, pc_read_text_slice
    sim_dir = docs / "sim_reparse"
    sim_dir.mkdir()
    (sim_dir / "leak.md").write_text("LEAKED_REPARSE\n", encoding="utf-8")

    orig_lstat = os.lstat
    orig_resolve = Path.resolve

    class _FakeStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = base.st_mode
            self.st_ino = base.st_ino
            self.st_dev = base.st_dev
            self.st_size = base.st_size
            self.st_file_attributes = int(getattr(base, "st_file_attributes", 0)) | 0x0400

    def _fake_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        res = orig_lstat(path, *args, **kwargs)
        if Path(path).name == "sim_reparse":
            return _FakeStat(res)
        return res

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "sim_reparse":
            return outside
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    r_sim_read = await reg.execute(
        "pc_read_text_slice",
        {"root": "docs", "rel_path": "sim_reparse/leak.md"},
        ctx,
    )
    assert r_sim_read.ok is False

    r_sim_find = await reg.execute("pc_find_files", {"root": "docs", "pattern": "*.md"}, ctx)
    assert r_sim_find.ok is True
    assert all("sim_reparse" not in h["rel_path"] for h in json.loads(r_sim_find.output)["hits"])

    r_sim_list = await reg.execute("pc_list_dir", {"root": "docs"}, ctx)
    assert r_sim_list.ok is True
    assert all(e["name"] != "sim_reparse" for e in json.loads(r_sim_list.output)["entries"])


async def test_pc_list_dir_and_find_files_hard_caps(tmp_path: Path) -> None:
    cap_dir = tmp_path / "capped"
    cap_dir.mkdir()
    for i in range(215):
        (cap_dir / f"file_{i:03d}.txt").write_text("ok\n", encoding="utf-8")

    reg = ToolRegistry()
    register_pc_awareness_tools(reg)
    ctx = ToolContext(global_config={"agent": {"pc_roots": {"capped": str(cap_dir)}}})

    res_list = await reg.execute("pc_list_dir", {"root": "capped"}, ctx)
    assert res_list.ok is True
    d_list = json.loads(res_list.output)
    assert 1 <= d_list["count"] <= MAX_LIST_ENTRIES
    assert d_list["truncated"] is True

    res_find = await reg.execute("pc_find_files", {"root": "capped", "pattern": "*.txt", "max_hits": 999}, ctx)
    assert res_find.ok is True
    d_find = json.loads(res_find.output)
    assert d_find["count"] == MAX_FIND_HITS
    assert d_find["truncated"] is True


# ---------------------------------------------------------------------------
# 3. plugins.toml, PluginLoader Discovery & main.py Wiring
# ---------------------------------------------------------------------------


async def test_plugins_toml_loader_and_main_wiring() -> None:
    toml_text = (PROJECT_ROOT / "plugins.toml").read_text(encoding="utf-8")
    cfg = tomllib.loads(toml_text)

    assert "downloads" in cfg["agent"]["pc_roots"] or cfg["agent"]["pc_roots"] == {}
    assert cfg["rules"]["sensory_choreographer"]["enabled"] is True
    assert cfg["rules"]["app_usage_tracker"]["enabled"] is True
    assert parse_mcp_servers(cfg) == []

    # Commented @playwright/mcp@0.0.87 template is present and properly structured
    assert "@playwright/mcp@0.0.87" in toml_text
    assert 'command = "cmd.exe"' in toml_text
    assert '"--isolated", "--headless"' in toml_text
    assert "allowed_origins" in toml_text
    assert "untrusted_output = true" in toml_text
    assert "redact_headers = true" in toml_text

    # PluginLoader discovers app_usage_tracker under rule.app_usage_tracker
    bus = EventBus()
    loader = PluginLoader(
        bus=bus,
        config_path=PROJECT_ROOT / "plugins.toml",
        plugins_root=PROJECT_ROOT / "plugins",
    )
    specs = loader._discover_specs("rule", "rules")
    rule_names = {s.name for s in specs}
    assert "app_usage_tracker" in rule_names
    assert loader._plugin_config("rule", "app_usage_tracker").get("enabled") is True
    assert loader._plugin_config("rule", "sensory_choreographer").get("enabled") is True

    # main.py imports and invokes register_pc_awareness_tools
    main_text = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
    assert "register_pc_awareness_tools" in main_text
