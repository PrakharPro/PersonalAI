from __future__ import annotations

import hashlib
import json
import socket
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
from core.rsi.verifier import RSIVerifier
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
        assert store.get_meta("schema_version") == "7"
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


def _write_live_probe_fixture(base_dir: Path) -> tuple[Path, Path, Path]:
    cfg_path = base_dir / "plugins.toml"
    cfg_path.write_text(
        '[app]\ndefault_pose = "chill"\nauto_launch_overlay = true\n\n'
        '[ws]\nhost = "127.0.0.1"\nport = 8765\n\n'
        '[reactions.avatar_ws]\nenabled = true\nhost = "127.0.0.1"\nport = 8765\n\n'
        '[senses.browser_bridge]\nenabled = true\nhost = "127.0.0.1"\nport = 8766\n\n'
        '[memory]\nenabled = true\ndb_path = "memory.db"\n\n'
        '[rules.idle_return]\nenabled = true\nstate_path = "presence_state.json"\n',
        encoding="utf-8",
    )

    overlay_script = base_dir / "fake_overlay.py"
    overlay_script.write_text(
        "import argparse, json, os, sys\n"
        "from websockets.sync.client import connect\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--ws-url', required=True)\n"
        "ap.add_argument('--config', required=True)\n"
        "args = ap.parse_args()\n"
        "with connect(args.ws_url, open_timeout=5.0, proxy=None) as ws:\n"
        "    ws.send(json.dumps({'type': 'hello', 'pid': os.getpid(), 'pose': 'chill', 'client': 'overlay'}))\n"
        "    while True:\n"
        "        raw = ws.recv(timeout=10.0)\n"
        "        msg = json.loads(raw)\n"
        "        mtype = msg.get('type')\n"
        "        if mtype == 'get_perf_stats':\n"
        "            ws.send(json.dumps({\n"
        "                'type': 'perf_stats',\n"
        "                'paint_count': 5,\n"
        "                'active_timers': 0,\n"
        "                'anim_fps': 0,\n"
        "                'request_id': msg.get('request_id'),\n"
        "            }))\n"
        "        elif mtype == 'shutdown':\n"
        "            break\n",
        encoding="utf-8",
    )

    main_script = base_dir / "fake_main.py"
    main_script.write_text(
        "import argparse, json, os, queue, sqlite3, subprocess, sys, threading, tomllib\n"
        "from websockets.sync.server import serve\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--config', required=True)\n"
        "args = ap.parse_args()\n"
        "assert 'DESKTOP_FRIEND_EXTERNAL_OVERLAY' not in os.environ, 'EXTERNAL_OVERLAY leaked to child'\n"
        "with open(args.config, 'rb') as fh:\n"
        "    cfg = tomllib.load(fh)\n"
        "conn = sqlite3.connect(cfg['memory']['db_path'])\n"
        "conn.execute('CREATE TABLE IF NOT EXISTS probe_lock (id INTEGER PRIMARY KEY)')\n"
        "conn.commit()\n"
        "ws_port = int(cfg['ws']['port'])\n"
        "state = {'overlay_ws': None, 'overlay_proc': None}\n"
        "perf_q = queue.Queue()\n"
        "stop_ev = threading.Event()\n"
        "srv_box = []\n"
        "\n"
        "def _handler(ws):\n"
        "    ws.send(json.dumps({'type': 'sync', 'pose': 'chill', 'visible': True, 'suspend_render': False}))\n"
        "    role = None\n"
        "    try:\n"
        "        while not stop_ev.is_set():\n"
        "            try:\n"
        "                raw = ws.recv(timeout=0.5)\n"
        "            except TimeoutError:\n"
        "                continue\n"
        "            msg = json.loads(raw)\n"
        "            mtype = msg.get('type')\n"
        "            if mtype == 'hello':\n"
        "                role = msg.get('client')\n"
        "                if role == 'overlay':\n"
        "                    state['overlay_ws'] = ws\n"
        "            elif mtype == 'perf_stats':\n"
        "                perf_q.put(msg)\n"
        "            elif mtype == 'get_perf_stats':\n"
        "                ov_ws = state['overlay_ws']\n"
        "                if ov_ws is not None:\n"
        "                    ov_ws.send(raw)\n"
        "                    ws.send(json.dumps(perf_q.get(timeout=3.0)))\n"
        "            elif mtype == 'quit_app':\n"
        "                ov_ws = state['overlay_ws']\n"
        "                if ov_ws is not None:\n"
        "                    ov_ws.send(json.dumps({'type': 'shutdown'}))\n"
        "                stop_ev.set()\n"
        "                if srv_box:\n"
        "                    threading.Thread(target=srv_box[0].shutdown, daemon=True).start()\n"
        "                break\n"
        "    except Exception:\n"
        "        pass\n"
        "\n"
        "with serve(_handler, '127.0.0.1', ws_port) as server:\n"
        "    srv_box.append(server)\n"
        "    ov_cmd = [sys.executable, r'" + str(overlay_script) + "', '--ws-url', f'ws://127.0.0.1:{ws_port}', '--config', args.config]\n"
        "    ov_proc = subprocess.Popen(ov_cmd)\n"
        "    state['overlay_proc'] = ov_proc\n"
        "    server.serve_forever()\n"
        "    ov_proc.wait(timeout=5.0)\n"
        "conn.close()\n",
        encoding="utf-8",
    )
    return cfg_path, main_script, overlay_script


def test_simulate_bind_failure_returns_skip_with_reason_not_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text(
        '[ws]\nhost = "127.0.0.1"\nport = 8765\n\n[memory]\ndb_path = "memory.db"\n',
        encoding="utf-8",
    )

    def _deny_bind(self: socket.socket, _addr: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(socket.socket, "bind", _deny_bind)
    res = v2res.run_verification_detailed(source_config_path=cfg_path)
    out = capsys.readouterr().out

    assert res.status == "SKIP"
    assert res.exit_code == v2res.EXIT_SKIP
    assert res.skip_code == "bind_denied"
    assert "Permission denied" in res.skip_reason
    assert res.gates["gate4_prefix_cache_invariance"] == "PASS"
    assert f"{v2res.SKIP_MARKER_PREFIX} bind_denied:" in out

    # Gate 4 failure during bind_denied must still report FAIL, never SKIP
    monkeypatch.setattr(
        v2res,
        "verify_prefix_cache_invariance",
        lambda *_a, **_kw: {
            "passed": False,
            "checks": 10,
            "unique_system_hashes": 2,
            "unique_tools_hashes": 1,
            "system_prefix_sha256": "0" * 64,
            "tools_sha256": "0" * 64,
            "leak_errors": ["drift"],
        },
    )
    res_fail = v2res.run_verification_detailed(source_config_path=cfg_path)
    assert res_fail.status == "FAIL"
    assert res_fail.exit_code == v2res.EXIT_FAIL
    assert res_fail.gates["gate4_prefix_cache_invariance"] == "FAIL"


def test_normal_bindable_run_strips_external_overlay_and_executes_real_measurements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path, main_script, overlay_script = _write_live_probe_fixture(tmp_path)
    monkeypatch.setenv("DESKTOP_FRIEND_EXTERNAL_OVERLAY", "1")
    monkeypatch.setenv("DESKTOP_FRIEND_WS_PORT", "1")

    res = v2res.run_verification_detailed(
        source_config_path=cfg_path,
        settle_s=0.5,
        idle_window_s=0.5,
        main_script=main_script,
        overlay_script=overlay_script,
        run_fullscreen_probe=False,
    )
    assert res.status == "PASS"
    assert res.exit_code == v2res.EXIT_PASS
    assert all(val == "PASS" for val in res.gates.values())


async def test_summary_strings_parse_in_key_value_format_with_distinct_skip(tmp_path: Path) -> None:
    skip_sum = v2res.format_resource_summary(
        "SKIP",
        {
            "gate1_overlay_rss": "SKIP",
            "gate2_idle_cpu": "SKIP",
            "gate3_zero_paint_idle_and_fullscreen": "SKIP",
            "gate4_prefix_cache_invariance": "PASS",
            "gate5_clean_teardown": "SKIP",
        },
        skip_code="bind_denied",
    )
    status, fields = v2res.parse_verification_summary(skip_sum)
    assert status == "SKIP"
    assert fields["resources"] == "SKIP:bind_denied"
    assert fields["reason"] == "bind_denied"
    assert fields["gate4_prefix_cache_invariance"] == "PASS"

    repo = tmp_path / "verifier_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    (repo / "scripts").mkdir()
    (repo / "core").mkdir()
    (repo / "core" / "brain.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "scripts" / "verify_v2_resources.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "core" / "brain.py").write_text("X = 2\n", encoding="utf-8")

    verifier = RSIVerifier(
        repo_root=repo,
        python_executable=sys.executable,
        run_pytest=False,
        run_evals=False,
        run_resources=True,
    )

    def _verify_with_resource_script(script_body: str) -> Any:
        (repo / "scripts" / "verify_v2_resources.py").write_text(script_body, encoding="utf-8")
        subprocess.run(["git", "add", "scripts/verify_v2_resources.py"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "update probe script"], cwd=str(repo), check=True, capture_output=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
        ).stdout.strip()
        return verifier.verify(repo, base_ref=head_sha)

    # 1. Explicit exit 77 + SKIP marker -> PASS with resources=SKIP:<reason_code>
    rep_skip = await _verify_with_resource_script(
        "print('VERIFICATION_RESOURCES_SKIP: bind_denied: PermissionError errno 13')\n"
        "raise SystemExit(77)\n"
    )
    assert rep_skip.all_passed is True
    assert rep_skip.resources_ok is True
    assert rep_skip.resources_skipped is True
    assert "bind_denied" in rep_skip.resources_skip_reason
    v_stat, v_fields = v2res.parse_verification_summary(rep_skip.summary)
    assert v_stat == "PASS"
    assert v_fields == {
        "safety": "PASS",
        "pytest": "PASS",
        "evals": "PASS",
        "resources": "SKIP:bind_denied",
    }

    # 2. Exit 77 WITHOUT skip marker -> FAIL (resources=FAIL), never silent skip
    rep_unmarked = await _verify_with_resource_script("raise SystemExit(77)\n")
    assert rep_unmarked.all_passed is False
    assert rep_unmarked.resources_ok is False
    assert rep_unmarked.resources_skipped is False
    u_stat, u_fields = v2res.parse_verification_summary(rep_unmarked.summary)
    assert u_stat == "FAIL"
    assert u_fields["resources"] == "FAIL"

    # 3. Exit 1 -> FAIL
    rep_fail = await _verify_with_resource_script("raise SystemExit(1)\n")
    assert rep_fail.all_passed is False
    f_stat, f_fields = v2res.parse_verification_summary(rep_fail.summary)
    assert f_stat == "FAIL"
    assert f_fields["resources"] == "FAIL"

    # 4. Exit 0 -> PASS
    rep_pass = await _verify_with_resource_script("raise SystemExit(0)\n")
    assert rep_pass.all_passed is True
    assert rep_pass.resources_skipped is False
    p_stat, p_fields = v2res.parse_verification_summary(rep_pass.summary)
    assert p_stat == "PASS"
    assert p_fields["resources"] == "PASS"


def test_regression_genuine_resource_violation_reports_fail_not_skip(tmp_path: Path) -> None:
    cfg_path, main_script, overlay_script = _write_live_probe_fixture(tmp_path)
    res = v2res.run_verification_detailed(
        source_config_path=cfg_path,
        settle_s=0.5,
        idle_window_s=0.5,
        rss_limit_mb=0.01,
        main_script=main_script,
        overlay_script=overlay_script,
        run_fullscreen_probe=False,
    )
    assert res.status == "FAIL"
    assert res.exit_code == v2res.EXIT_FAIL
    assert res.gates["gate1_overlay_rss"] == "FAIL"
    assert res.skip_code == ""
    parsed_status, parsed_fields = v2res.parse_verification_summary(res.summary)
    assert parsed_status == "FAIL"
    assert parsed_fields["resources"] == "FAIL"


def test_early_child_failure_terminates_leaf_and_releases_db(tmp_path: Path) -> None:
    cfg_path = tmp_path / "plugins.toml"
    cfg_path.write_text(
        '[ws]\nhost = "127.0.0.1"\nport = 8765\n\n[memory]\ndb_path = "memory.db"\n',
        encoding="utf-8",
    )
    pid_file = tmp_path / "child_pid.txt"
    bad_main = tmp_path / "bad_main.py"
    bad_main.write_text(
        "import argparse, pathlib, sqlite3, time, tomllib\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--config', required=True)\n"
        "args = ap.parse_args()\n"
        "with open(args.config, 'rb') as fh:\n"
        "    cfg = tomllib.load(fh)\n"
        "conn = sqlite3.connect(cfg['memory']['db_path'])\n"
        "conn.execute('CREATE TABLE IF NOT EXISTS t (id INTEGER)')\n"
        "conn.commit()\n"
        "pathlib.Path(r'" + str(pid_file) + "').write_text(str(__import__('os').getpid()), encoding='utf-8')\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="startup failed"):
        v2res.run_verification_detailed(
            source_config_path=cfg_path,
            main_script=bad_main,
            run_fullscreen_probe=False,
        )
    recorded_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert v2res.find_lingering_pids([recorded_pid]) == []
