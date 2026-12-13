from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

from core.projects.config import ProjectPolicyConfig, ProjectsConfig, _POLICY_ENTRY_RE
from core.rsi.agy_session import (
    VALID_AGY_MODES,
    _FORBIDDEN_FLAGS,
    resolve_agy_command_prefix,
)
from core.rsi.config import RSIConfig, sanitize_rsi_text
from core.tools.workspace import build_sanitized_subprocess_env

logger = logging.getLogger(__name__)

_VERSION_RE: re.Pattern[str] = re.compile(r"(\d+)\.(\d+)\.(\d+)")

_DESTRUCTIVE_CMD_DENY: tuple[str, ...] = (
    "command(Remove-Item)",
    "command(ri)",
    "command(rm)",
    "command(rmdir)",
    "command(rd)",
    "command(del)",
    "command(erase)",
    "command(Clear-Content)",
    "command(Move-Item)",
    "command(mi)",
    "command(mv)",
    "command(move)",
    "command(Rename-Item)",
)

_DESTRUCTIVE_GIT_DENY: tuple[str, ...] = (
    "command(git push)",
    "command(git reset --hard)",
    "command(git clean)",
    "command(git rebase)",
    "command(git filter-branch)",
    "command(git remote)",
    "command(git config --global)",
)

_SYSTEM_NETWORK_CMD_DENY: tuple[str, ...] = (
    "command(format)",
    "command(diskpart)",
    "command(reg)",
    "command(regedit)",
    "command(bcdedit)",
    "command(Set-ExecutionPolicy)",
    "command(schtasks)",
    "command(sc)",
    "command(takeown)",
    "command(icacls)",
    "command(Start-Process)",
    "command(runas)",
    "command(shutdown)",
    "command(Stop-Computer)",
    "command(Restart-Computer)",
    "command(Invoke-Expression)",
    "command(iex)",
    "command(cmd /c)",
    "command(powershell)",
    "command(pwsh)",
    "command(wsl)",
    "command(bash)",
    "command(curl)",
    "command(wget)",
    "command(Invoke-WebRequest)",
    "command(iwr)",
    "command(Invoke-RestMethod)",
    "command(irm)",
    "command(winget)",
    "command(choco)",
    "command(scoop)",
    "execute_url()",
)

_BASE_ASK_ENTRIES: tuple[str, ...] = (
    "command(python)",
    "command(py)",
    "command(pytest)",
    "command(node)",
    "command(npm)",
    "command(npx)",
    "command(pnpm)",
    "command(yarn)",
    "command(pip)",
    "command(uv)",
    "command(cargo)",
    "command(go)",
    "command(dotnet)",
    "command(java)",
    "command(mvn)",
    "command(gradle)",
    "read_url()",
)

_READ_ONLY_GIT_ALLOW: tuple[str, ...] = (
    "command(git status)",
    "command(git diff)",
    "command(git log)",
    "command(git show)",
)

_SAFE_WRITE_GIT_ALLOW: tuple[str, ...] = (
    *_READ_ONLY_GIT_ALLOW,
    "command(git init)",
    "command(git add)",
    "command(git commit)",
    "command(git branch)",
    "command(git switch)",
    "command(git checkout -b)",
)

_TEST_RUNNER_ALLOW: tuple[str, ...] = (
    "command(python -m pytest)",
    "command(pytest)",
    "command(npm test)",
    "command(npm run test)",
)

# Keep unused import referenced to verify forbidden CLI flags stay aligned with core.rsi.agy_session.
assert "-p" in _FORBIDDEN_FLAGS


@dataclass(frozen=True, slots=True)
class AgyPreflight:
    """Cached preflight check result for the project `agy` CLI binary and login state."""

    ok: bool
    binary_prefix: tuple[str, ...]
    version: tuple[int, int, int] | None
    version_str: str
    auth_ok: bool
    error_code: str | None
    detail: str


def _is_legacy_gemini_agy(prefix: Sequence[str]) -> bool:
    if not prefix:
        return False
    exe_str = str(prefix[-1]).strip()
    if not exe_str:
        return False
    try:
        legacy_dir = (Path.home() / ".gemini" / "bin").resolve(strict=False)
        cand = Path(exe_str).resolve(strict=False)
        return os.path.normcase(str(cand.parent)) == os.path.normcase(str(legacy_dir))
    except OSError:
        return False


def resolve_project_agy_prefix(
    cfg: ProjectsConfig,
    *,
    rsi_cfg: RSIConfig | None = None,
) -> list[str]:
    """Resolve `agy` command prefix with precedence: projects -> rsi -> %LOCALAPPDATA% -> PATH."""
    proj_bin = str(cfg.agy_binary or "").strip()
    if proj_bin:
        return resolve_agy_command_prefix(agy_binary=proj_bin)

    rsi_bin = str(rsi_cfg.agy_binary or "").strip() if rsi_cfg is not None else ""
    if rsi_bin:
        return resolve_agy_command_prefix(agy_binary=rsi_bin)

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        win_candidate = Path(local_appdata) / "agy" / "bin" / "agy.exe"
        if win_candidate.is_file():
            return resolve_agy_command_prefix(agy_binary=str(win_candidate))

    prefix = resolve_agy_command_prefix(agy_binary="")
    if _is_legacy_gemini_agy(prefix):
        from core.rsi.agy_session import AgyNotFoundError

        raise AgyNotFoundError(
            "Refusing to auto-select legacy agy CLI under ~/.gemini/bin/agy.exe; "
            "configure [projects].agy_binary or install agy >= 1.5.30."
        )
    return prefix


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
            env=build_sanitized_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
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
) -> dict[str, Any]:
    """Build ephemeral per-run `--settings` JSON policy overriding global `~/.gemini` grants."""
    if mode not in VALID_AGY_MODES:
        raise ValueError(f"Invalid agy mode {mode!r}; expected one of {sorted(VALID_AGY_MODES)}")

    _ = Path(project_dir).resolve(strict=False)
    eff_companion = Path(companion_repo).resolve(strict=False)
    home = Path.home()

    deny: list[str] = [
        *_DESTRUCTIVE_CMD_DENY,
        *_DESTRUCTIVE_GIT_DENY,
        *_SYSTEM_NETWORK_CMD_DENY,
    ]
    for env_var in ("APPDATA", "LOCALAPPDATA"):
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            deny.append(f"read_file({env_val})")

    deny.extend(
        [
            f"read_file({home / '.ssh'})",
            f"read_file({home / '.gemini'})",
            f"read_file({home / '.aws'})",
            f"read_file({eff_companion})",
            f"write_file({eff_companion})",
        ]
    )

    deny_seen: set[str] = {d.lower() for d in deny}
    for raw_entry in policy.extra_deny:
        clean = str(raw_entry or "").strip()
        if not _is_valid_policy_entry(clean):
            logger.warning("Dropping invalid extra_deny entry in policy builder: %r", raw_entry)
            continue
        if clean.lower() not in deny_seen:
            deny_seen.add(clean.lower())
            deny.append(clean)

    ask: list[str] = list(_BASE_ASK_ENTRIES)

    if mode == "plan":
        allow: list[str] = [g for g in _READ_ONLY_GIT_ALLOW if g.lower() not in deny_seen]
    else:
        allow = [g for g in _SAFE_WRITE_GIT_ALLOW if g.lower() not in deny_seen]
        allow_seen: set[str] = {a.lower() for a in allow}

        if policy.allow_test_commands:
            for item in _TEST_RUNNER_ALLOW:
                if item.lower() not in deny_seen and item.lower() not in allow_seen:
                    allow.append(item)
                    allow_seen.add(item.lower())
            ask = [a for a in ask if a != "command(pytest)"]

        if policy.allow_web_read and "read_url()" not in deny_seen:
            ask = [a for a in ask if a != "read_url()"]
            if "read_url()" not in allow_seen:
                allow.append("read_url()")
                allow_seen.add("read_url()")

        for raw_entry in policy.extra_allow:
            clean = str(raw_entry or "").strip()
            if not _is_valid_policy_entry(clean):
                logger.warning("Dropping invalid extra_allow entry in policy builder: %r", raw_entry)
                continue
            low = clean.lower()
            if low in deny_seen:
                logger.warning("Dropping extra_allow entry overridden by deny: %r", clean)
                continue
            if low not in allow_seen:
                allow.append(clean)
                allow_seen.add(low)
            ask = [a for a in ask if a.lower() != low]

    settings: dict[str, Any] = {
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": allow,
            "ask": ask,
            "deny": deny,
        },
    }
    if mode == "auto":
        settings["enableTerminalSandbox"] = True
    return settings


def write_session_settings(run_dir: Path, policy_dict: Mapping[str, Any]) -> Path:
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
