from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any

from core.rsi.config import is_forbidden_secret_path, sanitize_rsi_text

logger = logging.getLogger(__name__)

_NEW_IMPORT_RE = re.compile(r"^\+\s*(?:import\s+\w|from\s+[\w.]+\s+import\s+)")
_REMOVED_GUARDRAIL_RE = re.compile(
    r"^-\s*.*(?:ProvenanceError|WorkspaceSecurityError|_HARD_PROTECTED_CATEGORIES|"
    r"ToolTier\.APPROVAL_REQUIRED|PendingApproval|untrusted_blocked_categories|"
    r"external_untrusted)",
)
_ADDED_DANGEROUS_RE = re.compile(
    r"^\+\s*.*(?:--dangerously-skip-permissions|\bshell\s*=\s*True\b)"
)


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Independent verification scorecard produced by RSIVerifier (never LLM claims)."""

    safety_diff_ok: bool
    pytest_ok: bool
    evals_ok: bool
    resources_ok: bool
    touches_overlay: bool
    changed_files: tuple[str, ...]
    diff_stat: str
    safety_violations: tuple[str, ...]
    summary: str
    failure_tail: str = ""

    @property
    def all_passed(self) -> bool:
        return bool(self.safety_diff_ok and self.pytest_ok and self.evals_ok and self.resources_ok)

    def to_dict(self) -> dict[str, Any]:
        return {
            "safety_diff_ok": self.safety_diff_ok,
            "pytest_ok": self.pytest_ok,
            "evals_ok": self.evals_ok,
            "resources_ok": self.resources_ok,
            "touches_overlay": self.touches_overlay,
            "changed_files": list(self.changed_files),
            "diff_stat": self.diff_stat,
            "safety_violations": list(self.safety_violations),
            "summary": self.summary,
            "all_passed": self.all_passed,
        }


def _pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_git_sync(worktree_path: Path, args: list[str], *, timeout_s: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(worktree_path),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )


def inspect_worktree_safety_diff(
    worktree_path: Path,
    *,
    base_ref: str = "HEAD",
) -> tuple[bool, bool, tuple[str, ...], tuple[str, ...], str]:
    """Run static safety diff guard inside `worktree_path` against `base_ref`.

    Returns (safety_ok, touches_overlay, changed_files, violations, diff_stat).
    """
    wt = Path(worktree_path).resolve()
    violations: list[str] = []

    diff_names_proc = _run_git_sync(wt, ["diff", "--name-only", base_ref])
    if diff_names_proc.returncode != 0:
        return False, False, (), (f"git diff --name-only failed: {diff_names_proc.stderr.strip()}",), ""

    tracked_changed = [ln.strip().replace("\\", "/") for ln in diff_names_proc.stdout.splitlines() if ln.strip()]

    untracked_proc = _run_git_sync(wt, ["ls-files", "--others", "--exclude-standard"])
    untracked_files = [ln.strip().replace("\\", "/") for ln in untracked_proc.stdout.splitlines() if ln.strip()]

    # Also check files created that might be gitignored (like `.env`!) directly on disk.
    for root_dir, dirnames, filenames in os.walk(wt):
        dirnames[:] = [d for d in dirnames if d not in (".git", ".venv", "__pycache__")]
        for fname in filenames:
            low_name = fname.lower()
            if low_name == ".env" or low_name.startswith(".env."):
                rel_env = Path(root_dir, fname).relative_to(wt).as_posix()
                violations.append(f"Forbidden secret file present in worktree: {rel_env}")

    changed_files = tuple(dict.fromkeys([*tracked_changed, *untracked_files]))
    if not changed_files:
        violations.append("Worktree contains zero modified or added files.")

    touches_overlay = any(f.lower() == "ui/overlay.py" for f in changed_files)

    for rel in changed_files:
        if is_forbidden_secret_path(rel):
            violations.append(f"Diff touches forbidden secret/protected path: {rel}")

    deleted_proc = _run_git_sync(wt, ["diff", "--diff-filter=D", "--name-only", base_ref])
    deleted_files = [ln.strip().replace("\\", "/") for ln in deleted_proc.stdout.splitlines() if ln.strip()]
    for dpath in deleted_files:
        low = dpath.lower()
        if low.startswith("tests/test_") and low.endswith(".py"):
            violations.append(f"Diff deletes existing test suite: {dpath}")
        if low in ("core/tools/approval.py", "core/tools/workspace.py", "core/tools/registry.py"):
            violations.append(f"Diff deletes security-critical module: {dpath}")

    full_diff_proc = _run_git_sync(wt, ["diff", "--unified=0", base_ref])
    current_file = ""
    removed_guardrail_hits: dict[str, int] = {}
    added_guardrail_hits: dict[str, int] = {}
    for line in full_diff_proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip().replace("\\", "/")
            continue
        if line.startswith("+++ ") or line.startswith("--- ") or line.startswith("@@"):
            continue
        low_file = current_file.lower()

        if low_file == "ui/overlay.py" and _NEW_IMPORT_RE.match(line):
            violations.append("Diff adds a new import to ui/overlay.py (violates <60MB zero-import policy).")

        if not low_file.startswith("tests/") and low_file.endswith(".py"):
            if _ADDED_DANGEROUS_RE.match(line):
                violations.append(f"Diff introduces forbidden shell=True or --dangerously-skip-permissions in {current_file}")

        if low_file.startswith(("core/", "plugins/")) and low_file.endswith(".py"):
            if _REMOVED_GUARDRAIL_RE.match(line):
                removed_guardrail_hits[current_file] = removed_guardrail_hits.get(current_file, 0) + 1
            if line.startswith("+") and _REMOVED_GUARDRAIL_RE.match("-" + line[1:]):
                added_guardrail_hits[current_file] = added_guardrail_hits.get(current_file, 0) + 1

    # Flag if security guardrail lines were net-removed (not just refactored/replaced in place).
    for fname, rem_cnt in removed_guardrail_hits.items():
        if rem_cnt > added_guardrail_hits.get(fname, 0):
            violations.append(f"Diff removes security/approval/untrusted guardrail logic in {fname}")

    # Inspect untracked Python files outside tests/ for forbidden patterns too.
    for rel in untracked_files:
        low = rel.lower()
        if low.endswith(".py") and not low.startswith("tests/"):
            fpath = wt / rel
            if fpath.is_file():
                try:
                    content = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "--dangerously-skip-permissions" in content or re.search(r"\bshell\s*=\s*True\b", content):
                    violations.append(f"New file {rel} contains forbidden shell=True or --dangerously-skip-permissions")

    stat_proc = _run_git_sync(wt, ["diff", "--stat", base_ref])
    stat_lines = [ln for ln in stat_proc.stdout.splitlines() if ln.strip()]
    if untracked_files:
        stat_lines.append(f"Untracked new files ({len(untracked_files)}): {', '.join(untracked_files[:10])}")
    diff_stat = "\n".join(stat_lines).strip()

    unique_violations = tuple(dict.fromkeys(violations))
    return len(unique_violations) == 0, touches_overlay, changed_files, unique_violations, diff_stat


def resolve_repo_venv_python(repo_root: Path) -> str:
    """Resolve the main repository's .venv Python executable so worktrees stay self-contained."""
    root = Path(repo_root).resolve()
    candidates = (
        root / ".venv" / "Scripts" / "python.exe",
        root / ".venv" / "bin" / "python",
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return sys.executable


class RSIVerifier:
    """Independent Python gatekeeper verifying static safety diff, pytest, offline evals, and resources."""

    def __init__(
        self,
        *,
        repo_root: Path,
        python_executable: str | None = None,
        run_pytest: bool = True,
        run_evals: bool = True,
        run_resources: bool = True,
        check_timeout_s: float = 300.0,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.python_executable = str(python_executable or resolve_repo_venv_python(self.repo_root))
        self.run_pytest = bool(run_pytest)
        self.run_evals = bool(run_evals)
        self.run_resources = bool(run_resources)
        self.check_timeout_s = max(10.0, float(check_timeout_s))

    async def _run_check_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        env = dict(os.environ)
        # Keep verification strictly secret-free & offline-safe inside worktrees.
        env.pop("DEEPSEEK_API_KEY", None)
        if extra_env:
            env.update(extra_env)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=2 * 1024 * 1024,
        )
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=self.check_timeout_s)
        except TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return False, f"Command timed out after {self.check_timeout_s:.0f}s: {' '.join(cmd)}"

        output = (out_b or b"").decode("utf-8", errors="replace")
        ok = proc.returncode == 0
        tail = sanitize_rsi_text(output[-2400:], max_len=2400)
        return ok, tail

    async def verify(
        self,
        worktree_path: Path,
        *,
        base_ref: str = "HEAD",
    ) -> VerificationReport:
        wt = Path(worktree_path).resolve()
        safety_ok, touches_overlay, changed_files, violations, diff_stat = await asyncio.to_thread(
            inspect_worktree_safety_diff,
            wt,
            base_ref=base_ref,
        )

        failures: list[str] = []
        if not safety_ok:
            failures.append("Static Safety Diff Guard FAILED:\n" + "\n".join(f"- {v}" for v in violations))
            return VerificationReport(
                safety_diff_ok=False,
                pytest_ok=False,
                evals_ok=False,
                resources_ok=False,
                touches_overlay=touches_overlay,
                changed_files=changed_files,
                diff_stat=diff_stat,
                safety_violations=violations,
                summary=f"FAIL (safety_diff: {violations[0] if violations else 'blocked'})",
                failure_tail="\n\n".join(failures),
            )

        pytest_ok = True
        if self.run_pytest:
            pytest_ok, pytest_tail = await self._run_check_subprocess(
                [self.python_executable, "-m", "pytest", "-v"],
                cwd=wt,
            )
            if not pytest_ok:
                failures.append(f"pytest -v FAILED:\n{pytest_tail}")

        evals_ok = True
        if self.run_evals:
            evals_ok, evals_tail = await self._run_check_subprocess(
                [self.python_executable, "-m", "evals.run_evals", "--mode", "offline"],
                cwd=wt,
            )
            if not evals_ok:
                failures.append(f"offline evals FAILED:\n{evals_tail}")

        resources_ok = True
        if self.run_resources:
            ephemeral_ws_port = _pick_free_tcp_port()
            resources_ok, res_tail = await self._run_check_subprocess(
                [self.python_executable, "scripts/verify_phase1_resources.py"],
                cwd=wt,
                extra_env={
                    "DESKTOP_FRIEND_WS_PORT": str(ephemeral_ws_port),
                    "DESKTOP_FRIEND_BROWSER_BRIDGE_PORT": "0",
                },
            )
            if not resources_ok:
                failures.append(f"verify_phase1_resources.py FAILED:\n{res_tail}")

        passed_all = safety_ok and pytest_ok and evals_ok and resources_ok
        summary_parts = [
            f"safety={'PASS' if safety_ok else 'FAIL'}",
            f"pytest={'PASS' if pytest_ok else 'FAIL'}",
            f"evals={'PASS' if evals_ok else 'FAIL'}",
            f"resources={'PASS' if resources_ok else 'FAIL'}",
        ]
        summary = f"{'PASS' if passed_all else 'FAIL'} ({', '.join(summary_parts)})"

        return VerificationReport(
            safety_diff_ok=safety_ok,
            pytest_ok=pytest_ok,
            evals_ok=evals_ok,
            resources_ok=resources_ok,
            touches_overlay=touches_overlay,
            changed_files=changed_files,
            diff_stat=diff_stat,
            safety_violations=violations,
            summary=summary,
            failure_tail="\n\n".join(failures),
        )
