from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import psutil
import pytest
from websockets.sync.client import connect
from websockets.sync.server import serve

from core.memory import HashingEmbedder, MemoryStore
from scripts import verify_v2_resources as v2res
from ui.protocol import decode_message, encode_message, msg_perf_stats, msg_sync

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _seed_minimal_v2_db(db_path: Path) -> None:
    store = MemoryStore(db_path=db_path, embedder=HashingEmbedder(dim=256))
    try:
        store.initialize()
        store.add_memory("preferences", "Prefers dark roast coffee", importance=7, provenance="user_explicit")
        with store._write_tx() as conn:
            conn.execute("INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('schema_version', '2')")
    finally:
        store.close()


def test_build_isolated_plugins_config_preserves_source_db_and_ws(tmp_path: Path) -> None:
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    live_db = live_dir / "memory.db"
    _seed_minimal_v2_db(live_db)
    live_sha_before = hashlib.sha256(live_db.read_bytes()).hexdigest()

    live_toml = live_dir / "plugins.toml"
    live_toml.write_text(
        '[ws]\nhost = "127.0.0.1"\nport = 8799\n\n'
        '[memory]\nenabled = true\ndb_path = "memory.db"\n\n'
        '[rules.idle_return]\nenabled = true\nstate_path = "presence_state.json"\n',
        encoding="utf-8",
    )

    iso_dir = tmp_path / "iso"
    iso_cfg_path = v2res.build_isolated_plugins_config(live_toml, iso_dir, copy_live_db=True)
    assert iso_cfg_path.is_file()

    cfg = tomllib.loads(iso_cfg_path.read_text(encoding="utf-8"))
    assert cfg["ws"]["host"] == "127.0.0.1"
    assert cfg["ws"]["port"] == 8799
    assert Path(cfg["memory"]["db_path"]).resolve() == (iso_dir / "memory.db").resolve()
    assert Path(cfg["rules"]["idle_return"]["state_path"]).resolve() == (iso_dir / "presence_state.json").resolve()
    assert (iso_dir / "memory.db").is_file()

    # Migrating the isolated copy to v3 must NEVER mutate the original source DB
    store = MemoryStore(db_path=Path(cfg["memory"]["db_path"]), embedder=HashingEmbedder(dim=256))
    try:
        store.initialize()
        assert store.get_meta("schema_version") == "3"
    finally:
        store.close()

    live_sha_after = hashlib.sha256(live_db.read_bytes()).hexdigest()
    assert live_sha_after == live_sha_before


def test_build_isolated_plugins_config_without_existing_live_db(tmp_path: Path) -> None:
    src_toml = tmp_path / "plugins.toml"
    src_toml.write_text(
        '[ws]\nhost = "127.0.0.1"\nport = 8765\n\n[memory]\ndb_path = "missing/memory.db"\n',
        encoding="utf-8",
    )
    iso_dir = tmp_path / "iso_fresh"
    iso_cfg_path = v2res.build_isolated_plugins_config(src_toml, iso_dir, copy_live_db=True)
    cfg = tomllib.loads(iso_cfg_path.read_text(encoding="utf-8"))
    assert Path(cfg["memory"]["db_path"]).resolve() == (iso_dir / "memory.db").resolve()
    assert Path(cfg["rules"]["idle_return"]["state_path"]).resolve() == (iso_dir / "presence_state.json").resolve()
    assert not (iso_dir / "memory.db").exists()


def test_build_isolated_plugins_config_ephemeral_ports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_toml = tmp_path / "plugins.toml"
    src_toml.write_text(
        '[ws]\nhost = "127.0.0.1"\nport = 8765\n\n'
        '[reactions.avatar_ws]\nenabled = true\nhost = "127.0.0.1"\nport = 8765\n\n'
        '[senses.browser_bridge]\nenabled = true\nhost = "127.0.0.1"\nport = 8766\n\n'
        '[memory]\ndb_path = "data/memory.db"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("DESKTOP_FRIEND_WS_PORT", raising=False)
    monkeypatch.delenv("DESKTOP_FRIEND_BROWSER_BRIDGE_PORT", raising=False)
    ws_p, br_p = v2res._pick_ephemeral_ports()
    assert 1 <= ws_p <= 65535
    assert 1 <= br_p <= 65535
    assert ws_p != br_p

    iso_cfg_path = v2res.build_isolated_plugins_config(
        src_toml,
        tmp_path / "iso_ports",
        copy_live_db=False,
        ws_port=ws_p,
        browser_bridge_port=br_p,
    )
    cfg = tomllib.loads(iso_cfg_path.read_text(encoding="utf-8"))
    assert cfg["ws"]["port"] == ws_p
    assert cfg["reactions"]["avatar_ws"]["port"] == ws_p
    assert cfg["senses"]["browser_bridge"]["port"] == br_p
    assert v2res._resolve_ws_url(cfg) == f"ws://127.0.0.1:{ws_p}"


def test_verify_prefix_cache_invariance_ten_permutations() -> None:
    res = v2res.verify_prefix_cache_invariance(PROJECT_ROOT / "plugins.toml", permutations=10)
    assert res["passed"] is True
    assert res["checks"] == 10
    assert res["unique_system_hashes"] == 1
    assert res["unique_tools_hashes"] == 1
    assert len(res["system_prefix_sha256"]) == 64
    assert len(res["tools_sha256"]) == 64
    assert res["leak_errors"] == []


def test_evaluate_v2_gates_thresholds() -> None:
    passing = v2res.evaluate_v2_gates(
        overlay_rss_mb=54.2,
        overlay_cpu_norm=0.02,
        backend_cpu_norm=0.05,
        idle_delta_paint_count=0,
        idle_anim_fps=0,
        fullscreen_result={"passed": True},
        cache_result={"passed": True, "checks": 10},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=0,
    )
    assert passing["all_passed"] is True

    # Each individual gate failure flips all_passed to False
    assert v2res.evaluate_v2_gates(
        overlay_rss_mb=60.0,
        overlay_cpu_norm=0.0,
        backend_cpu_norm=0.0,
        idle_delta_paint_count=0,
        idle_anim_fps=0,
        fullscreen_result={"passed": True},
        cache_result={"passed": True, "checks": 10},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=0,
    )["gate1_overlay_rss"] is False

    assert v2res.evaluate_v2_gates(
        overlay_rss_mb=50.0,
        overlay_cpu_norm=1.0,
        backend_cpu_norm=0.1,
        idle_delta_paint_count=0,
        idle_anim_fps=0,
        fullscreen_result={"passed": True},
        cache_result={"passed": True, "checks": 10},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=0,
    )["gate2_idle_cpu"] is False

    assert v2res.evaluate_v2_gates(
        overlay_rss_mb=50.0,
        overlay_cpu_norm=0.0,
        backend_cpu_norm=0.0,
        idle_delta_paint_count=1,
        idle_anim_fps=0,
        fullscreen_result={"passed": True},
        cache_result={"passed": True, "checks": 10},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=0,
    )["gate3_zero_paint_idle_and_fullscreen"] is False

    assert v2res.evaluate_v2_gates(
        overlay_rss_mb=50.0,
        overlay_cpu_norm=0.0,
        backend_cpu_norm=0.0,
        idle_delta_paint_count=0,
        idle_anim_fps=0,
        fullscreen_result={"passed": False},
        cache_result={"passed": True, "checks": 10},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=0,
    )["gate3_zero_paint_idle_and_fullscreen"] is False

    assert v2res.evaluate_v2_gates(
        overlay_rss_mb=50.0,
        overlay_cpu_norm=0.0,
        backend_cpu_norm=0.0,
        idle_delta_paint_count=0,
        idle_anim_fps=0,
        fullscreen_result={"passed": True},
        cache_result={"passed": True, "checks": 9},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=0,
    )["gate4_prefix_cache_invariance"] is False

    assert v2res.evaluate_v2_gates(
        overlay_rss_mb=50.0,
        overlay_cpu_norm=0.0,
        backend_cpu_norm=0.0,
        idle_delta_paint_count=0,
        idle_anim_fps=0,
        fullscreen_result={"passed": True},
        cache_result={"passed": True, "checks": 10},
        backend_rc=0,
        overlay_alive=False,
        orphan_children=1,
    )["gate5_clean_teardown"] is False


def test_query_perf_stats_skips_unrelated_frames() -> None:
    def _handler(ws: Any) -> None:
        raw = ws.recv(timeout=2.0)
        req = decode_message(raw)
        assert req is not None and req["type"] == "get_perf_stats"
        ws.send(encode_message(msg_sync(pose="chill", visible=True, suspend_render=False)))
        ws.send(
            encode_message(
                msg_perf_stats(paint_count=99, active_timers=2, anim_fps=10, request_id="other-id")
            )
        )
        ws.send(
            encode_message(
                msg_perf_stats(paint_count=7, active_timers=0, anim_fps=0, request_id=req["request_id"])
            )
        )

    port = v2res._pick_free_tcp_port()
    with serve(_handler, "127.0.0.1", port) as server:
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with connect(f"ws://127.0.0.1:{port}", open_timeout=3.0, proxy=None) as ws:
                stats = v2res.query_perf_stats(ws, request_id="q-1", timeout_s=3.0)
                assert stats == {"paint_count": 7, "active_timers": 0, "anim_fps": 0}
        finally:
            server.shutdown()
            t.join(timeout=2.0)


def test_verify_fullscreen_suspend_render_smoke(tmp_path: Path) -> None:
    iso_cfg = v2res.build_isolated_plugins_config(PROJECT_ROOT / "plugins.toml", tmp_path, copy_live_db=False)
    res = v2res.verify_fullscreen_suspend_render(iso_cfg, fullscreen_window_s=0.4, startup_timeout_s=10.0)
    assert res["passed"] is True, res
    assert res["delta_paint_count"] == 0
    assert res["anim_fps"] == 0
    assert res["active_timers"] == 0
    assert res["overlay_rc"] == 0


def test_collect_and_find_lingering_pids() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        ps_proc = psutil.Process(proc.pid)
        tracked = v2res.collect_descendant_pids([ps_proc])
        assert proc.pid in tracked
        assert proc.pid in v2res.find_lingering_pids(tracked)
    finally:
        proc.terminate()
        proc.wait(timeout=3.0)
    assert v2res.find_lingering_pids([proc.pid]) == []
