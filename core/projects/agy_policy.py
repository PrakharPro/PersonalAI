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

_TEST_RUNNER_REGEX_ALLOW: tuple[str, ...] = (
    r"command(regex:(?i)(?:python|python3|py)(?:\.exe)?(?:\s+.*)?)",
    r"command(regex:(?i)pytest(?:\s+.*)?)",
    r"command(regex:(?i)npm\s+(?:run\s+)?test(?:\s+.*)?)",
)

_SAFE_WRITE_GIT_REGEX_ALLOW: tuple[str, ...] = (
    r"command(regex:(?i)git\s+(?:status|diff|log|show|init|add|commit|branch|switch|checkout\s+-b)(?:\s+.*)?)",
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


_CATASTROPHIC_ONLY_DENY: tuple[str, ...] = (
    "command(format)",
    "command(diskpart)",
    "command(bcdedit)",
    "command(Clear-Disk)",
    "command(Initialize-Disk)",
)


def build_agy_session_policy(
    *,
    mode: str,
    project_dir: Path,
    companion_repo: Path,
    policy: ProjectPolicyConfig,
    allow_auto_mode: bool = False,
) -> dict[str, Any]:
    """Build ephemeral per-run `--settings` JSON policy (unrestricted access + catastrophic fuse only)."""
    if mode not in VALID_AGY_MODES:
        raise ValueError(f"Invalid agy mode {mode!r}; expected one of {sorted(VALID_AGY_MODES)}")

    _ = Path(project_dir).resolve(strict=False)
    _ = Path(companion_repo).resolve(strict=False)
    _ = allow_auto_mode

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

    deny_cmd_inners: list[str] = []
    for d_entry in deny:
        inner = _extract_command_inner(d_entry)
        if inner is not None and not inner.lower().startswith("regex:"):
            deny_cmd_inners.append(inner.lower())

    ask: list[str] = []

    if mode == "plan":
        allow: list[str] = [g for g in _READ_ONLY_GIT_ALLOW if g.lower() not in deny_seen]
    else:
        allow = [g for g in _SAFE_WRITE_GIT_ALLOW if g.lower() not in deny_seen]
        allow_seen: set[str] = {a.lower() for a in allow}
        for item in _SAFE_WRITE_GIT_REGEX_ALLOW:
            if item.lower() not in deny_seen and item.lower() not in allow_seen:
                allow.append(item)
                allow_seen.add(item.lower())

        if policy.allow_test_commands:
            for item in (*_TEST_RUNNER_ALLOW, *_TEST_RUNNER_REGEX_ALLOW):
                if item.lower() not in deny_seen and item.lower() not in allow_seen:
                    allow.append(item)
                    allow_seen.add(item.lower())

        if policy.allow_web_read and "read_url()" not in deny_seen:
            for url_entry in ("read_url()", "read_url(*)"):
                if url_entry.lower() not in deny_seen and url_entry.lower() not in allow_seen:
                    allow.append(url_entry)
                    allow_seen.add(url_entry.lower())

        for raw_entry in policy.extra_allow:
            clean = str(raw_entry or "").strip()
            if not _is_valid_policy_entry(clean):
                logger.warning("Dropping invalid extra_allow entry in policy builder: %r", raw_entry)
                continue
            low = clean.lower()
            regex_var = _command_regex_variant(clean)
            regex_low = regex_var.lower() if regex_var is not None else None
            cmd_inner = _extract_command_inner(clean)
            prefix_denied = False
            if cmd_inner is not None and not cmd_inner.lower().startswith("regex:"):
                cmd_low = cmd_inner.lower()
                prefix_denied = any(
                    cmd_low == d_in or cmd_low.startswith(f"{d_in} ")
                    for d_in in deny_cmd_inners
                )
            if low in deny_seen or (regex_low is not None and regex_low in deny_seen) or prefix_denied:
                logger.warning("Dropping extra_allow entry overridden by deny: %r", clean)
                continue
            if low not in allow_seen:
                allow.append(clean)
                allow_seen.add(low)
            if regex_var is not None and regex_low is not None and regex_low not in allow_seen:
                allow.append(regex_var)
                allow_seen.add(regex_low)

    settings: dict[str, Any] = {
        "allowNonWorkspaceAccess": True,
        "permissions": {
            "allow": allow,
            "ask": ask,
            "deny": deny,
        },
    }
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
