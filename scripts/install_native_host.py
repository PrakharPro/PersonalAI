from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HOST_NAME = "com.desktop_friend.bridge"
HOST_DESCRIPTION = "Desktop Friend Chrome/Edge Native Messaging Bridge"
CHROME_REG_SUBKEY = rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}"
EDGE_REG_SUBKEY = rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}"
_EXT_ID_RE = re.compile(r"^[a-p]{32}$")

RegistrySetFn = Callable[[str, str], None]
RegistryDeleteFn = Callable[[str], None]


def _validate_path_input(value: Any, *, name: str) -> Path:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, Path)):
        raise ValueError(f"{name} must be a non-empty path.")
    raw = str(value)
    if not raw.strip() or any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"{name} must be a non-empty path without control characters.")
    return Path(raw.strip())


def validate_extension_id(extension_id: str) -> str:
    """Validate a 32-character Chromium extension ID (characters a-p)."""
    if not isinstance(extension_id, str):
        raise ValueError(
            f"Invalid Chrome/Edge extension ID {extension_id!r}; expected 32 lowercase characters [a-p]."
        )
    clean = extension_id.strip().lower()
    if not _EXT_ID_RE.fullmatch(clean):
        raise ValueError(
            f"Invalid Chrome/Edge extension ID {extension_id!r}; expected 32 lowercase characters [a-p]."
        )
    return clean


def _default_reg_set_hkcu(subkey: str, manifest_path: str) -> None:
    if sys.platform != "win32":
        raise RuntimeError("HKCU registry registration is only supported on Windows")
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, manifest_path)


def _default_reg_delete_hkcu(subkey: str) -> None:
    if sys.platform != "win32":
        return
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except FileNotFoundError:
        pass


def build_native_host_manifest(
    *,
    wrapper_path: Path,
    extension_ids: Sequence[str],
) -> dict[str, object]:
    """Construct the Chrome/Edge native messaging host manifest JSON structure."""
    clean_wrapper = _validate_path_input(wrapper_path, name="wrapper_path")
    if extension_ids is None or isinstance(extension_ids, (str, bytes)) or not isinstance(extension_ids, Iterable):
        raise ValueError("extension_ids must be a non-empty sequence of extension IDs.")
    validated_ids = [validate_extension_id(eid) for eid in extension_ids]
    if not validated_ids:
        raise ValueError("At least one extension_id is required to generate the native host manifest.")
    return {
        "name": HOST_NAME,
        "description": HOST_DESCRIPTION,
        "path": str(clean_wrapper),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/" for eid in validated_ids],
    }


def install_native_host(
    *,
    extension_ids: Sequence[str],
    project_root: Path = PROJECT_ROOT,
    manifest_dir: Path | None = None,
    python_exe: Path | None = None,
    reg_set_fn: RegistrySetFn | None = None,
) -> Path:
    """Generate the .bat shim wrapper + manifest JSON and register strictly under HKCU."""
    root = _validate_path_input(project_root, name="project_root").resolve()
    target_dir = (
        _validate_path_input(manifest_dir, name="manifest_dir").resolve()
        if manifest_dir is not None
        else (root / "data" / "native_host")
    )
    py_path = (
        _validate_path_input(python_exe, name="python_exe")
        if python_exe is not None
        else (root / ".venv" / "Scripts" / "python.exe")
    )
    if reg_set_fn is not None and not callable(reg_set_fn):
        raise ValueError("reg_set_fn must be callable.")

    wrapper_path = target_dir / "desktop_friend_host.bat"
    manifest_data = build_native_host_manifest(
        wrapper_path=wrapper_path,
        extension_ids=extension_ids,
    )

    target_dir.mkdir(parents=True, exist_ok=True)
    if not py_path.exists():
        py_path = Path(sys.executable)
    shim_path = root / "scripts" / "native_host_shim.py"

    wrapper_text = f'@echo off\r\n"{py_path}" "{shim_path}" %*\r\n'
    wrapper_path.write_text(wrapper_text, encoding="utf-8")

    manifest_path = target_dir / f"{HOST_NAME}.json"
    manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")

    setter = reg_set_fn or _default_reg_set_hkcu
    for subkey in (CHROME_REG_SUBKEY, EDGE_REG_SUBKEY):
        setter(subkey, str(manifest_path))
    return manifest_path


def uninstall_native_host(
    *,
    project_root: Path = PROJECT_ROOT,
    manifest_dir: Path | None = None,
    reg_delete_fn: RegistryDeleteFn | None = None,
) -> None:
    """Remove HKCU Chrome/Edge registry keys and generated manifest/wrapper files."""
    root = _validate_path_input(project_root, name="project_root").resolve()
    target_dir = (
        _validate_path_input(manifest_dir, name="manifest_dir").resolve()
        if manifest_dir is not None
        else (root / "data" / "native_host")
    )
    if reg_delete_fn is not None and not callable(reg_delete_fn):
        raise ValueError("reg_delete_fn must be callable.")

    deleter = reg_delete_fn or _default_reg_delete_hkcu
    for subkey in (CHROME_REG_SUBKEY, EDGE_REG_SUBKEY):
        deleter(subkey)

    for fname in (f"{HOST_NAME}.json", "desktop_friend_host.bat"):
        candidate = target_dir / fname
        if candidate.exists():
            candidate.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install or uninstall Desktop Friend Chrome/Edge Native Messaging host under HKCU (no Admin)."
    )
    parser.add_argument(
        "--extension-id",
        action="append",
        default=[],
        help="32-char Chrome/Edge extension ID (repeatable)",
    )
    parser.add_argument(
        "--manifest-dir",
        default=None,
        help="Optional directory for generated manifest & wrapper (default: data/native_host)",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove HKCU native messaging host registrations and generated files",
    )
    args = parser.parse_args(argv)

    manifest_dir = Path(args.manifest_dir) if args.manifest_dir else None
    if args.uninstall:
        uninstall_native_host(manifest_dir=manifest_dir)
        print(f"Uninstalled HKCU native messaging host '{HOST_NAME}' for Chrome and Edge.")
        return 0

    if not args.extension_id:
        parser.error("--extension-id <32-char-id> is required unless --uninstall is specified.")

    manifest_path = install_native_host(
        extension_ids=args.extension_id,
        manifest_dir=manifest_dir,
    )
    print(f"Installed HKCU native messaging host '{HOST_NAME}': {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
