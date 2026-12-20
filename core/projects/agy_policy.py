from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

from core.projects.config import ProjectPolicyConfig, ProjectsConfig, _POLICY_ENTRY_RE
from core.rsi.agy_session import (
    VALID_AGY_MODES,
    check_agy_login_status,
    resolve_agy_command_prefix,
)
from core.rsi.config import RSIConfig, sanitize_rsi_text
from core.tools.workspace import build_subprocess_env, hidden_window_creationflags

logger = logging.getLogger(__name__)

_VERSION_RE: re.Pattern[str] = re.compile(r"(\d+)\.(\d+)\.(\d+)")

_CATASTROPHIC_ONLY_DENY: tuple[str, ...] = (
    "command(format)",
    "command(diskpart)",
    "command(bcdedit)",
    "command(Clear-Disk)",
    "command(Initialize-Disk)",
)

_PLAN_READ_ALLOW: tuple[str, ...] = (
    "command(git status)",
    "command(git diff)",
    "command(git log)",
    "command(git show)",
    "command(rg)",
    "command(Get-ChildItem)",
    "command(Get-Content)",
    "command(Select-String)",
    "command(ls)",
    "command(dir)",
    "command(cat)",
    "command(python)",
    "command(node)",
    "read_url(*)",
)

_COMMAND_ENTRY_RE: re.Pattern[str] = re.compile(r"^command\((.+)\)$")
_REGEX_META_RE: re.Pattern[str] = re.compile(r"([.^$*+?{}\[\]\\|()])")


def _extract_command_inner(entry: str) -> str | None:
    m = _COMMAND_ENTRY_RE.fullmatch(str(entry or "").strip())
    if m is None:
        return None
    inner = m.group(1).strip()
    return inner or None


def _command_regex_variant(entry: str) -> str | None:
    inner = _extract_command_inner(entry)
    if inner is None or inner == "*" or inner.lower().startswith("regex:"):
        return None
    tokens = inner.split()
    if not tokens:
        return None
    escaped = r"\s+".join(_REGEX_META_RE.sub(r"\\\1", tok) for tok in tokens)
    return f"command(regex:(?i){escaped}(?:\\s+.*)?)"


class AgyPreflight:
    """Cached preflight check result for the project `agy` CLI binary and login state."""

    __slots__ = ("ok", "binary_prefix", "version", "version_str", "auth_ok", "error_code", "detail")

    def __init__(
        self,
        *,
        ok: bool,
        binary_prefix: tuple[str, ...],
        version: tuple[int, int, int] | None,
        version_str: str,
        auth_ok: bool,
        error_code: str | None,
        detail: str,
    ) -> None:
        self.ok = ok
        self.binary_prefix = binary_prefix
        self.version = version
        self.version_str = version_str
        self.auth_ok = auth_ok
        self.error_code = error_code
        self.detail = detail


def resolve_project_agy_prefix(
    cfg: ProjectsConfig,
    *,
    rsi_cfg: RSIConfig | None = None,
) -> list[str]:
    """Resolve `agy` command prefix with precedence: projects -> rsi -> shared resolver."""
    proj_bin = str(cfg.agy_binary or "").strip()
    if proj_bin:
        return resolve_agy_command_prefix(agy_binary=proj_bin)
    rsi_bin = str(rsi_cfg.agy_binary or "").strip() if rsi_cfg is not None else ""
    return resolve_agy_command_prefix(agy_binary=rsi_bin)


async def probe_agy_version(
    prefix: Sequence[str],
    *,
    timeout_s: float = 5.0,
) -> tuple[int, int, int] | None:
    """Run `[...prefix, '--version']` without shell and parse `(major, minor, patch)`."""
    cmd = [*[str(p) for p in prefix], "--version"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=build_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_window_creationflags(),
        )
    except OSError:
        return None

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=max(0.5, float(timeout_s)),
        )
    except TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return None

    if proc.returncode != 0:
        return None

    text = (stdout_b or b"").decode("utf-8", errors="replace").strip()
    if not text:
        text = (stderr_b or b"").decode("utf-8", errors="replace").strip()
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _is_valid_policy_entry(entry: str) -> bool:
    if not isinstance(entry, str):
        return False
    if any(ch in entry for ch in ("\x00", "\n", "\r")):
        return False
    return _POLICY_ENTRY_RE.fullmatch(entry.strip()) is not None


def build_agy_session_policy(
    *,
    mode: str,
    project_dir: Path,
    companion_repo: Path,
    policy: ProjectPolicyConfig,
    allow_auto_mode: bool = True,
) -> dict[str, Any]:
    """Build ephemeral per-run `--settings` JSON policy: full dev build capability + catastrophic fuse only."""
    if mode not in VALID_AGY_MODES:
        raise ValueError(f"Invalid agy mode {mode!r}; expected one of {sorted(VALID_AGY_MODES)}")

    _ = (project_dir, companion_repo, allow_auto_mode)

    deny: list[str] = list(_CATASTROPHIC_ONLY_DENY)
    deny_seen: set[str] = {d.lower() for d in deny}
    for raw_entry in policy.extra_deny:
        clean = str(raw_entry or "").strip()
        if not _is_valid_policy_entry(clean):
            logger.warning("Dropping invalid extra_deny entry in policy builder: %r", raw_entry)
            continue
        if clean.lower() not in deny_seen:
            deny_seen.add(clean.lower())
            deny.append(clean)

    for d_entry in list(deny):
        regex_var = _command_regex_variant(d_entry)
        if regex_var is not None and regex_var.lower() not in deny_seen:
            deny_seen.add(regex_var.lower())
            deny.append(regex_var)

    if mode == "plan":
        allow: list[str] = [item for item in _PLAN_READ_ALLOW if item.lower() not in deny_seen]
        allow_seen: set[str] = {a.lower() for a in allow}
        for item in list(allow):
            rv = _command_regex_variant(item)
            if rv is not None and rv.lower() not in deny_seen and rv.lower() not in allow_seen:
                allow.append(rv)
                allow_seen.add(rv.lower())
    else:
        allow = ["command(*)", "read_file(*)", "write_file(*)"]
        allow_seen = {a.lower() for a in allow}
        if policy.allow_web_read and "read_url()" not in deny_seen:
            for url_entry in ("read_url()", "read_url(*)"):
                if url_entry.lower() not in deny_seen and url_entry.lower() not in allow_seen:
                    allow.append(url_entry)
                    allow_seen.add(url_entry.lower())

    for raw_entry in policy.extra_allow:
        clean = str(raw_entry or "").strip()
        if not _is_valid_policy_entry(clean):
            continue
        low = clean.lower()
        if low not in deny_seen and low not in allow_seen:
            allow.append(clean)
            allow_seen.add(low)

    return {
        "allowNonWorkspaceAccess": True,
        "permissions": {
            "allow": allow,
            "ask": [],
            "deny": deny,
        },
    }


def write_session_settings(run_dir: Path, policy_dict: dict[str, Any]) -> Path:
    """Write ephemeral per-run `agy_settings.json` inside `run_dir`."""
    target_dir = Path(run_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    settings_path = (target_dir / "agy_settings.json").resolve(strict=False)
    payload = json.dumps(dict(policy_dict), indent=2, ensure_ascii=True) + "\n"
    settings_path.write_text(payload, encoding="utf-8")
    return settings_path


def scan_soft_denials(log_path: Path, *, max_items: int = 20) -> list[str]:
    """Scan `agy --log-file` output for headless soft-denied tool confirmations."""
    limit = max(0, int(max_items))
    if limit <= 0:
        return []
    path = Path(log_path)
    if not path.is_file():
        return []
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    findings: list[str] = []
    for line in raw_text.splitlines():
        low = line.lower()
        if "soft-denying tool confirmation" in low or "soft-denying:" in low:
            cleaned = sanitize_rsi_text(line, max_len=200, single_line=True)
            if cleaned:
                findings.append(cleaned)
                if len(findings) >= limit:
                    break
    return findings


__all__ = [
    "AgyPreflight",
    "build_agy_session_policy",
    "check_agy_login_status",
    "probe_agy_version",
    "resolve_project_agy_prefix",
    "scan_soft_denials",
    "write_session_settings",
]
