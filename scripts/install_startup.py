from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STARTUP_SCRIPT_NAME = "DesktopFriend.vbs"


def default_startup_dir() -> Path:
    """Return the current user's Windows Startup folder path (no Admin required)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _escape_vbs(value: str) -> str:
    return value.replace('"', '""')


def _validate_vbs_path(value: Any, *, name: str) -> Path:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, Path)):
        raise ValueError(f"{name} must be a non-empty path.")
    raw = str(value)
    if not raw.strip() or any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"{name} must be a non-empty path without control characters.")
    return Path(raw.strip())


def build_vbs_launcher(
    project_root: Path,
    pythonw_exe: Path,
    *,
    entry_script: str = "launcher.py",
) -> str:
    """Build a silent VBScript launcher (window style 0) invoking pythonw.exe launcher.py."""
    clean_root = _validate_vbs_path(project_root, name="project_root")
    clean_pyw = _validate_vbs_path(pythonw_exe, name="pythonw_exe")
    if (
        not isinstance(entry_script, str)
        or not entry_script.strip()
        or any(ch in entry_script for ch in ("\x00", "\r", "\n"))
    ):
        raise ValueError("entry_script must be a non-empty string without control characters.")
    root_escaped = _escape_vbs(str(clean_root))
    pyw_escaped = _escape_vbs(str(clean_pyw))
    script_escaped = _escape_vbs(entry_script.strip())
    # Inside VBScript string: ""{pyw}"" ""launcher.py"" -> "{pyw}" "launcher.py"
    cmd_escaped = f'""{pyw_escaped}"" ""{script_escaped}""'
    return (
        'Set WshShell = CreateObject("WScript.Shell")\n'
        f'WshShell.CurrentDirectory = "{root_escaped}"\n'
        f'WshShell.Run "{cmd_escaped}", 0, False\n'
    )


def install_startup(
    *,
    project_root: Path = PROJECT_ROOT,
    startup_dir: Path | None = None,
    pythonw_exe: Path | None = None,
) -> Path:
    """Write DesktopFriend.vbs into the user Startup folder."""
    root = _validate_vbs_path(project_root, name="project_root").resolve()
    target_dir = (
        _validate_vbs_path(startup_dir, name="startup_dir").resolve()
        if startup_dir is not None
        else default_startup_dir()
    )
    if pythonw_exe is not None:
        pyw_path = _validate_vbs_path(pythonw_exe, name="pythonw_exe")
    else:
        pyw_path = root / ".venv" / "Scripts" / "pythonw.exe"
        if not pyw_path.exists():
            candidate = Path(sys.executable).with_name("pythonw.exe")
            pyw_path = candidate if candidate.exists() else Path(sys.executable)

    target_dir.mkdir(parents=True, exist_ok=True)
    vbs_path = target_dir / STARTUP_SCRIPT_NAME
    vbs_path.write_text(build_vbs_launcher(root, pyw_path), encoding="utf-8")
    return vbs_path


def remove_startup(*, startup_dir: Path | None = None) -> bool:
    """Remove DesktopFriend.vbs from the user Startup folder if it exists."""
    target_dir = (
        _validate_vbs_path(startup_dir, name="startup_dir").resolve()
        if startup_dir is not None
        else default_startup_dir()
    )
    vbs_path = target_dir / STARTUP_SCRIPT_NAME
    if vbs_path.exists():
        vbs_path.unlink()
        return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install or remove silent Windows Startup launcher for Desktop Friend."
    )
    parser.add_argument("--remove", action="store_true", help="Remove the Startup launcher")
    parser.add_argument("--status", action="store_true", help="Check whether the Startup launcher exists")
    parser.add_argument("--startup-dir", default=None, help="Override Windows Startup directory")
    args = parser.parse_args(argv)

    startup_dir = Path(args.startup_dir) if args.startup_dir else None
    target_dir = Path(startup_dir).resolve() if startup_dir is not None else default_startup_dir()
    vbs_path = target_dir / STARTUP_SCRIPT_NAME

    if args.status:
        print(f"Startup launcher ({vbs_path}): {'installed' if vbs_path.exists() else 'not installed'}")
        return 0

    if args.remove:
        removed = remove_startup(startup_dir=startup_dir)
        print(f"Removed {vbs_path}" if removed else f"Not installed ({vbs_path})")
        return 0

    installed_path = install_startup(startup_dir=startup_dir)
    print(f"Installed silent Windows Startup launcher: {installed_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
