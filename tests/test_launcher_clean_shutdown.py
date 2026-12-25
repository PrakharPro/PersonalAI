from __future__ import annotations

from pathlib import Path
import sys
import time

import launcher


def test_supervisor_does_not_respawn_overlay_on_clean_user_quit(tmp_path: Path) -> None:
    repo = tmp_path / "quit_repo"
    (repo / "ui").mkdir(parents=True)
    (repo / "data").mkdir(parents=True)
    (repo / "plugins.toml").write_text(
        "[app]\nauto_launch_overlay = true\n[ws]\nhost = '127.0.0.1'\nport = 8765\n",
        encoding="utf-8",
    )

    overlay_starts = repo / "data" / "overlay_starts.txt"
    (repo / "ui" / "overlay.py").write_text(
        "import os, pathlib, time\n"
        "p = pathlib.Path('data/overlay_starts.txt')\n"
        "with p.open('a', encoding='utf-8') as f: f.write(f'{os.getpid()}\\n')\n"
        "time.sleep(0.2)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    # Simulate a backend that does not immediately exit on its own (e.g. WS disconnected or slow shutdown)
    (repo / "main.py").write_text(
        "import time\n"
        "time.sleep(30.0)\n",
        encoding="utf-8",
    )

    sup = launcher.UpgradeSupervisor(
        repo_root=repo,
        config_path=repo / "plugins.toml",
        python_executable=sys.executable,
        main_script=repo / "main.py",
        overlay_script=repo / "ui" / "overlay.py",
        mirror_stderr=False,
    )
    t0 = time.monotonic()
    rc = sup.run()
    elapsed = time.monotonic() - t0

    assert rc == 0
    # Overlay MUST launch only ONCE and NEVER respawn after a clean rc=0 user exit!
    starts = [ln.strip() for ln in overlay_starts.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(starts) == 1
    # Supervisor must bound backend wait and shut down promptly (well under the 30s sleep!)
    assert elapsed < 12.0


def test_supervisor_still_respawns_overlay_on_nonzero_crash(tmp_path: Path) -> None:
    repo = tmp_path / "crash_repo"
    (repo / "ui").mkdir(parents=True)
    (repo / "data").mkdir(parents=True)
    (repo / "plugins.toml").write_text(
        "[app]\nauto_launch_overlay = true\n[ws]\nhost = '127.0.0.1'\nport = 8765\n",
        encoding="utf-8",
    )

    overlay_starts = repo / "data" / "overlay_starts.txt"
    # First run crashes with rc=1; second run stays alive until backend exits
    (repo / "ui" / "overlay.py").write_text(
        "import os, pathlib, time\n"
        "p = pathlib.Path('data/overlay_starts.txt')\n"
        "prev = len(p.read_text(encoding='utf-8').splitlines()) if p.is_file() else 0\n"
        "with p.open('a', encoding='utf-8') as f: f.write(f'{os.getpid()}\\n')\n"
        "if prev == 0:\n"
        "    raise SystemExit(1)\n"
        "time.sleep(10.0)\n",
        encoding="utf-8",
    )
    # Backend waits until overlay has respawned once (2 lines in overlay_starts.txt), then exits cleanly
    (repo / "main.py").write_text(
        "import pathlib, time\n"
        "p = pathlib.Path('data/overlay_starts.txt')\n"
        "deadline = time.monotonic() + 8.0\n"
        "while time.monotonic() < deadline:\n"
        "    if p.is_file() and len([x for x in p.read_text(encoding='utf-8').splitlines() if x.strip()]) >= 2:\n"
        "        break\n"
        "    time.sleep(0.1)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )

    sup = launcher.UpgradeSupervisor(
        repo_root=repo,
        config_path=repo / "plugins.toml",
        python_executable=sys.executable,
        main_script=repo / "main.py",
        overlay_script=repo / "ui" / "overlay.py",
        mirror_stderr=False,
    )
    rc = sup.run()
    assert rc == 0
    starts = [ln.strip() for ln in overlay_starts.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(starts) >= 2
