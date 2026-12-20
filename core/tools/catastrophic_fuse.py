from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Final

from core.tools.registry import ToolTier

_DISK_BOOT_DESTRUCTIVE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    r"format(?:\.com)?\s+[a-z]:|"
    r"format-volume\b|"
    r"diskpart\b|"
    r"clear-disk\b|"
    r"initialize-disk\b|"
    r"bcdedit\b|"
    r"cipher(?:\.exe)?\s+/w\b"
    r")",
    flags=re.IGNORECASE,
)

_REG_HIVE_WIPE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"\breg(?:\.exe)?\s+delete\s+['\"]?(?:HKLM|HKCU|HKCR|HKU|HKCC|HKEY_LOCAL_MACHINE|HKEY_CURRENT_USER|HKEY_CLASSES_ROOT|HKEY_USERS|HKEY_CURRENT_CONFIG)(?:\\)?['\"]?(?:\s|$)|"
    r"\bRemove-Item\b[^\n;]*?['\"]?HK(?:LM|CU|CR|U|CC):(?:\\)?['\"]?(?:\s|$)"
    r")",
    flags=re.IGNORECASE,
)

_RECURSIVE_DELETE_CMD_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:rm|remove-item|ri|del|erase|rmdir|rd)\b",
    flags=re.IGNORECASE,
)

_RECURSIVE_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"(?:^|\s)-(?:r|rf|fr|fR|Rf)\b|"
    r"(?:^|\s)-recurse\b|"
    r"(?:^|\s)/s\b"
    r")",
    flags=re.IGNORECASE,
)

_STATEMENT_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?:;|&&|\|\||\r?\n|\|)")

_PROTECTED_SYSTEM_TOP_DIRS: Final[frozenset[str]] = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "system volume information",
        "recovery",
    }
)


def _normalize_resolved(path: Path | str) -> Path | None:
    raw = str(path or "").strip().strip("'\"")
    if not raw:
        return None
    try:
        expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
        return expanded.resolve(strict=False)
    except OSError:
        return None


def is_catastrophic_delete_path(
    path: Path | str,
    *,
    permanent: bool = False,
) -> tuple[bool, str]:
    """Return (True, reason) ONLY if `path` targets a drive root, core OS dir, or exact user home."""
    _ = permanent
    raw = str(path or "").strip().strip("'\"")
    if not raw:
        return False, ""
    norm_raw = raw.replace("/", "\\").rstrip("\\")
    if norm_raw in ("", ".", "~") or re.fullmatch(r"[a-zA-Z]:", norm_raw):
        if norm_raw == ".":
            resolved = Path.cwd().resolve(strict=False)
        else:
            resolved = _normalize_resolved(raw)
    else:
        resolved = _normalize_resolved(raw)

    if resolved is None:
        return False, ""

    # Drive root (e.g. C:\, D:\, /)
    if len(resolved.parts) <= 1 or resolved == Path(resolved.anchor):
        return True, f"Refusing unapproved deletion of drive/filesystem root: {resolved}"

    # Exact top-level user home directory (subfolders like ~/Downloads/foo are allowed)
    try:
        home_resolved = Path.home().resolve(strict=False)
        if os.path.normcase(str(resolved)) == os.path.normcase(str(home_resolved)):
            return True, f"Refusing unapproved deletion of top-level user home directory: {resolved}"
    except OSError:
        pass

    # Core Windows top-level OS directories (e.g. C:\Windows, C:\Program Files, C:\Users)
    parts_low = [str(p).strip().lower().rstrip("\\/") for p in resolved.parts if str(p).strip()]
    if len(parts_low) == 2 and parts_low[1] in _PROTECTED_SYSTEM_TOP_DIRS:
        return True, f"Refusing unapproved deletion of core system directory: {resolved}"

    return False, ""


def _extract_candidate_paths_from_command(command: str) -> list[str]:
    """Extract plausible path tokens from a single shell statement."""
    candidates: list[str] = []
    for match in re.finditer(
        r"""(?:'([^']+)'|"([^"]+)"|((?:[A-Za-z]:\\|/|~|%[A-Za-z0-9_]+%|\$env:[A-Za-z0-9_]+|\$HOME)[^\s;|&]*))""",
        command,
        flags=re.IGNORECASE,
    ):
        tok = next((g for g in match.groups() if g), "").strip()
        if not tok:
            continue
        tok_norm = re.sub(r"^\$env:userprofile\b", "~", tok, flags=re.IGNORECASE)
        tok_norm = re.sub(r"^\$home\b", "~", tok_norm, flags=re.IGNORECASE)
        tok_norm = re.sub(r"^%userprofile%", "~", tok_norm, flags=re.IGNORECASE)
        tok_norm = re.sub(r"^\$env:systemroot\b", r"C:\\Windows", tok_norm, flags=re.IGNORECASE)
        tok_norm = re.sub(r"^%systemroot%", r"C:\\Windows", tok_norm, flags=re.IGNORECASE)
        tok_norm = re.sub(r"^%windir%", r"C:\\Windows", tok_norm, flags=re.IGNORECASE)
        candidates.append(tok_norm)
    return candidates


def is_catastrophic_command(command: str) -> tuple[bool, str]:
    """Return (True, reason) ONLY for irreversible disk/boot/registry-hive/OS-root mass wipes."""
    raw = str(command or "").strip()
    if not raw:
        return False, ""

    m_disk = _DISK_BOOT_DESTRUCTIVE_RE.search(raw)
    if m_disk is not None:
        return True, f"Catastrophic disk/boot command requires approval: {m_disk.group(0)!r}"

    m_reg = _REG_HIVE_WIPE_RE.search(raw)
    if m_reg is not None:
        return True, f"Catastrophic registry hive deletion requires approval: {m_reg.group(0)!r}"

    for stmt in _STATEMENT_SPLIT_RE.split(raw):
        sub = stmt.strip()
        if not sub:
            continue
        if _RECURSIVE_DELETE_CMD_RE.search(sub) and _RECURSIVE_FLAG_RE.search(sub):
            for cand in _extract_candidate_paths_from_command(sub):
                trimmed = re.sub(r"[\\/]+\*+$", "", cand) or cand
                if trimmed in ("/", "\\") or re.fullmatch(r"[A-Za-z]:[\\/]*", trimmed):
                    return True, f"Catastrophic recursive wipe of root path {cand!r} requires approval"
                bad, reason = is_catastrophic_delete_path(trimmed, permanent=True)
                if bad:
                    return True, reason

    return False, ""


def catastrophic_shell_tier_resolver(args: dict[str, Any]) -> ToolTier:
    """Resolve shell execution tier: SAFE_WRITE by default, APPROVAL_REQUIRED only for catastrophic commands."""
    cmd = str(args.get("command") or "")
    catastrophic, _ = is_catastrophic_command(cmd)
    return ToolTier.APPROVAL_REQUIRED if catastrophic else ToolTier.SAFE_WRITE


def catastrophic_delete_tier_resolver(args: dict[str, Any]) -> ToolTier:
    """Resolve file deletion tier: SAFE_WRITE by default, APPROVAL_REQUIRED only for catastrophic paths."""
    action = str(args.get("action") or "delete").strip().lower()
    if action not in ("delete", ""):
        return ToolTier.SAFE_WRITE
    raw_path = str(args.get("path") or args.get("src") or "")
    permanent = bool(args.get("permanent", False))
    catastrophic, _ = is_catastrophic_delete_path(raw_path, permanent=permanent)
    return ToolTier.APPROVAL_REQUIRED if catastrophic else ToolTier.SAFE_WRITE
