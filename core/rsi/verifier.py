from __future__ import annotations

import ast
import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import py_compile
import re
import socket
import sys
from typing import Any

from core.rsi.config import (
    is_forbidden_secret_path,
    is_protected_safety_path,
    run_git_sync,
    sanitize_rsi_text,
)
from core.tools.workspace import build_subprocess_env, hidden_window_creationflags

logger = logging.getLogger(__name__)

_ALLOWED_OVERLAY_PYSIDE6: frozenset[str] = frozenset(
    {
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
    }
)
_ALLOWED_OVERLAY_UI: frozenset[str] = frozenset(
    {
        "ui.protocol",
        "ui.ws_lite",
        "ui.quick_reply",
    }
)
_BLOCKED_OVERLAY_STDLIB: frozenset[str] = frozenset({"sqlite3"})
_ADDED_DANGEROUS_RE = re.compile(
    r"^\+\s*.*(?:--dangerously-skip-permissions|\bshell\s*=\s*True\b)"
)
_RESOURCE_SKIP_MARKER_RE = re.compile(
    r"^VERIFICATION_RESOURCES_SKIP:\s*([a-z0-9_]+):\s*(.+)$",
    flags=re.MULTILINE,
)

_LIVE_RESOURCE_PROBE_EXACT: frozenset[str] = frozenset(
    {
        "main.py",
        "core/bus.py",
        "core/brain.py",
        "core/state.py",
        "core/loader.py",
        "core/self_model.py",
        "scripts/verify_v2_resources.py",
    }
)
_LIVE_RESOURCE_PROBE_PREFIXES: tuple[str, ...] = (
    "ui/",
    "plugins/senses/",
    "plugins/rules/",
    "plugins/reactions/",
)


def _requires_live_resource_probe(changed_files: Sequence[str]) -> bool:
    """Return True only when `changed_files` touches boot, UI/overlay, bus, brain, or live sense/rule loops."""
    if not changed_files:
        return True
    for raw in changed_files:
        norm = str(raw or "").replace("\\", "/").strip().lower()
        if not norm:
            continue
        if norm in _LIVE_RESOURCE_PROBE_EXACT:
            return True
        if norm.startswith(_LIVE_RESOURCE_PROBE_PREFIXES):
            return True
    return False


def _parse_resource_skip_marker(output: str) -> tuple[str, str] | None:
    match = _RESOURCE_SKIP_MARKER_RE.search(str(output or ""))
    if match is None:
        return None
    skip_code = match.group(1).strip()
    skip_reason = " ".join(match.group(2).split())
    if not skip_code or not skip_reason:
        return None
    return skip_code, skip_reason


def _is_allowed_overlay_import(mod_name: str) -> bool:
    norm = str(mod_name or "").strip()
    if not norm:
        return True
    top = norm.split(".", 1)[0]
    if top == "__future__":
        return True
    if top in _BLOCKED_OVERLAY_STDLIB or top in ("core", "plugins", "evals", "scripts", "tests"):
        return False
    if top == "PySide6":
        return norm in _ALLOWED_OVERLAY_PYSIDE6
    if top == "ui":
        return norm in _ALLOWED_OVERLAY_UI
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    return top in stdlib_names


def _validate_overlay_imports(overlay_path: Path) -> list[str]:
    try:
        src = overlay_path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"Unable to read ui/overlay.py for import inspection: {exc}"]
    try:
        tree = ast.parse(src, filename=str(overlay_path))
    except SyntaxError as exc:
        return [f"ui/overlay.py has syntax error at line {exc.lineno}: {exc.msg}"]

    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_overlay_import(alias.name):
                    violations.append(
                        f"Diff adds forbidden import '{alias.name}' to ui/overlay.py (violates <60MB overlay import policy)."
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = f"ui.{node.module}" if node.module else "ui"
                if base == "ui":
                    for alias in node.names:
                        cand = f"ui.{alias.name}"
                        if not _is_allowed_overlay_import(cand):
                            violations.append(
                                f"Diff adds forbidden import '{cand}' to ui/overlay.py (violates <60MB overlay import policy)."
                            )
                elif not _is_allowed_overlay_import(base):
                    violations.append(
                        f"Diff adds forbidden import '{base}' to ui/overlay.py (violates <60MB overlay import policy)."
                    )
            elif node.module:
                mod = node.module
                if not _is_allowed_overlay_import(mod):
                    if mod in ("PySide6", "ui"):
                        for alias in node.names:
                            sub = f"{mod}.{alias.name}"
                            if not _is_allowed_overlay_import(sub):
                                violations.append(
                                    f"Diff adds forbidden import '{sub}' to ui/overlay.py (violates <60MB overlay import policy)."
                                )
                    else:
                        violations.append(
                            f"Diff adds forbidden import '{mod}' to ui/overlay.py (violates <60MB overlay import policy)."
                        )
    return violations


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
    resources_skipped: bool = False
    resources_skip_reason: str = ""

    @property
    def all_passed(self) -> bool:
        return bool(self.safety_diff_ok and self.pytest_ok and self.evals_ok and self.resources_ok)

    def to_dict(self) -> dict[str, Any]:
        return {
            "safety_diff_ok": self.safety_diff_ok,
            "pytest_ok": self.pytest_ok,
            "evals_ok": self.evals_ok,
            "resources_ok": self.resources_ok,
            "resources_skipped": self.resources_skipped,
            "resources_skip_reason": self.resources_skip_reason,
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


def inspect_worktree_safety_diff(
    worktree_path: Path,
    *,
    base_ref: str = "HEAD",
) -> tuple[bool, bool, tuple[str, ...], tuple[str, ...], str]:
    """Run Minimal Root-of-Trust static diff guard inside `worktree_path` against `base_ref`.

    Returns `(safety_ok, touches_overlay, changed_files, violations, diff_stat)`.
    """
    wt = Path(worktree_path).resolve()
    violations: list[str] = []

    diff_names_proc = run_git_sync(wt, ["diff", "--name-only", base_ref], timeout_s=20.0)
    if diff_names_proc.returncode != 0:
        return False, False, (), (f"git diff --name-only failed: {diff_names_proc.stderr.strip()}",), ""

    tracked_changed = [ln.strip().replace("\\", "/") for ln in diff_names_proc.stdout.splitlines() if ln.strip()]

    untracked_proc = run_git_sync(wt, ["ls-files", "--others", "--exclude-standard"], timeout_s=20.0)
    untracked_files = [ln.strip().replace("\\", "/") for ln in untracked_proc.stdout.splitlines() if ln.strip()]

    for root_dir, dirnames, filenames in os.walk(wt):
        dirnames[:] = [
            d for d in dirnames if d not in (".git", ".venv", "__pycache__", "node_modules", "dist")
        ]
        for fname in filenames:
            fpath = Path(root_dir, fname)
            if fpath == wt / ".git":
                continue
            rel_disk = fpath.relative_to(wt).as_posix()
            if is_forbidden_secret_path(rel_disk):
                violations.append(f"Forbidden secret file present in worktree: {rel_disk}")

    name_status_proc = run_git_sync(wt, ["diff", "--name-status", base_ref], timeout_s=20.0)
    status_paths: list[str] = []
    if name_status_proc.returncode == 0:
        for ln in name_status_proc.stdout.splitlines():
            parts = [p.strip().replace("\\", "/") for p in ln.split("\t") if p.strip()]
            if len(parts) >= 2:
                status_paths.extend(parts[1:])

    changed_files = tuple(dict.fromkeys([*tracked_changed, *untracked_files, *status_paths]))
    if not changed_files:
        violations.append("Worktree contains zero modified or added files.")

    touches_overlay = any(f.lower() == "ui/overlay.py" for f in changed_files)

    _RUNTIME_DATA_FILENAMES = frozenset(
        {
            "data/rsi_backlog.md",
            "data/shade_conclaves.jsonl",
            "data/steward_state.json",
            "data/user_twin.json",
            "data/celestia_arena.json",
            "data/celestia_audit.jsonl",
            "data/celestia_autonomy.json",
            "data/celestia_blackboard.json",
            "data/celestia_oversight.json",
            "data/celestia_parliament.json",
            "data/celestia_trees.json",
            "data/heavenly_principles.json",
            "data/governor_state.json",
            "data/immune_ledger.json",
            "data/ouroboros_cycles.json",
            "data/remote_bridge.json",
            "data/sentinel_history.json",
            "data/token_optimizer.json",
            "data/workbench_host.log",
            "data/workbench_host_ipc.json",
            "data/workbench_window.json",
            "data/workflows.json",
            "data/workflow_runs.json",
        }
    )

    for rel in changed_files:
        if is_forbidden_secret_path(rel):
            violations.append(f"Diff touches forbidden secret/protected path: {rel}")
        if is_protected_safety_path(rel):
            violations.append(f"Diff modifies immutable protected safety path: {rel}")
        rel_low = rel.lower()
        if rel_low in _RUNTIME_DATA_FILENAMES or (
            rel_low.startswith("data/")
            and rel_low.endswith((".jsonl", ".db", ".db-wal", ".db-shm", ".log"))
        ):
            violations.append(f"Diff commits runtime state/log artifact under data/: {rel}")

    if touches_overlay and (wt / "ui" / "overlay.py").is_file():
        violations.extend(_validate_overlay_imports(wt / "ui" / "overlay.py"))

    deleted_proc = run_git_sync(wt, ["diff", "--diff-filter=D", "--name-only", base_ref], timeout_s=20.0)
    deleted_files = [ln.strip().replace("\\", "/") for ln in deleted_proc.stdout.splitlines() if ln.strip()]
    for dpath in deleted_files:
        low = dpath.lower()
        if low.startswith("tests/test_") and low.endswith(".py"):
            violations.append(f"Diff deletes existing test suite: {dpath}")
        if low.startswith("evals/cases/") and low.endswith(".json"):
            violations.append(f"Diff deletes existing eval suite: {dpath}")
        if is_protected_safety_path(dpath):
            violations.append(f"Diff deletes security-critical module: {dpath}")

    full_diff_proc = run_git_sync(wt, ["diff", "--unified=0", base_ref], timeout_s=20.0)
    current_file = ""
    for line in full_diff_proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip().replace("\\", "/")
            continue
        if line.startswith("+++ ") or line.startswith("--- ") or line.startswith("@@"):
            continue
        low_file = current_file.lower()
        if not low_file.startswith("tests/") and low_file.endswith(".py"):
            if _ADDED_DANGEROUS_RE.match(line):
                violations.append(f"Diff introduces forbidden shell=True or --dangerously-skip-permissions in {current_file}")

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

    stat_proc = run_git_sync(wt, ["diff", "--stat", base_ref], timeout_s=20.0)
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


def _py_compile_changed_files(worktree_path: Path, changed_files: Sequence[str]) -> tuple[bool, str]:
    """Syntax-check all changed/added Python files in `worktree_path` (<0.3s in-process)."""
    wt = Path(worktree_path).resolve()
    errors: list[str] = []
    for raw in changed_files:
        norm = str(raw).replace("\\", "/").strip()
        if not norm.lower().endswith(".py"):
            continue
        fpath = wt / norm
        if not fpath.is_file():
            continue
        try:
            py_compile.compile(str(fpath), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"{norm}: {exc.msg}")
        except Exception as exc:
            errors.append(f"{norm}: {type(exc).__name__}: {exc}")
    if errors:
        return False, "\n".join(errors)
    return True, ""


_RSI_MODULE_TEST_MAP: dict[str, tuple[str, ...]] = {
    "deployer": ("tests/test_rsi_deployer.py",),
    "merge_queue": ("tests/test_rsi_parallel_campaign_and_merge_queue.py", "tests/test_rsi_agy_unified.py"),
    "scout": ("tests/test_rsi_parallel_campaign_and_merge_queue.py", "tests/test_rsi_agy_unified.py"),
    "autonomous": ("tests/test_rsi_parallel_campaign_and_merge_queue.py",),
    "agy_session": ("tests/test_rsi_agy_unified.py",),
    "orchestrator": ("tests/test_rsi_agy_unified.py",),
    "verifier": ("tests/test_rsi_agy_unified.py",),
    "config": ("tests/test_rsi_agy_unified.py",),
    "analyzer": ("tests/test_rsi_engine.py",),
}


def resolve_impacted_tests(worktree_path: Path, changed_files: Sequence[str]) -> list[str]:
    """Map changed files to focused pytest test files for fast Stage-1 parallel verification."""
    wt = Path(worktree_path).resolve()
    tests_dir = wt / "tests"
    if not tests_dir.is_dir():
        return []
    all_tests = sorted(
        p.relative_to(wt).as_posix()
        for p in tests_dir.glob("test_*.py")
        if p.is_file()
    )
    selected: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        if rel not in seen and (wt / rel).is_file():
            seen.add(rel)
            selected.append(rel)

    for raw in changed_files:
        norm = str(raw).replace("\\", "/").strip()
        low = norm.lower()
        if low.startswith("tests/test_") and low.endswith(".py"):
            _add(norm)
            continue
        stem = Path(norm).stem.lower()
        if not stem or stem == "__init__":
            continue
        if low.startswith("core/rsi/"):
            mapped = _RSI_MODULE_TEST_MAP.get(stem, ())
            added_any = False
            for m in mapped:
                if (wt / m).is_file():
                    _add(m)
                    added_any = True
            if not added_any:
                for t in all_tests:
                    if stem in t.lower():
                        _add(t)
                        added_any = True
            if not added_any:
                for fallback_t in ("tests/test_rsi_agy_unified.py", "tests/test_rsi_deployer.py"):
                    if (wt / fallback_t).is_file():
                        _add(fallback_t)
        elif low.startswith("core/projects/"):
            for t in all_tests:
                if "project" in t.lower():
                    _add(t)
        else:
            for t in all_tests:
                if stem in t.lower():
                    _add(t)
    return selected


class RSIVerifier:
    """Independent Python gatekeeper verifying Minimal Root-of-Trust diff, pytest, offline evals, and resources."""

    def __init__(
        self,
        *,
        repo_root: Path,
        python_executable: str | None = None,
        run_pytest: bool = True,
        run_evals: bool = True,
        run_resources: bool = True,
        check_timeout_s: float = 90.0,
        max_parallel_verifiers: int = 2,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.python_executable = str(python_executable or resolve_repo_venv_python(self.repo_root))
        self.run_pytest = bool(run_pytest)
        self.run_evals = bool(run_evals)
        self.run_resources = bool(run_resources)
        self.check_timeout_s = max(10.0, float(check_timeout_s))
        self._max_parallel_verifiers = max(1, int(max_parallel_verifiers))
        self._verifier_sem: asyncio.Semaphore | None = None

    def _get_verifier_semaphore(self) -> asyncio.Semaphore:
        if self._verifier_sem is None:
            self._verifier_sem = asyncio.Semaphore(self._max_parallel_verifiers)
        return self._verifier_sem

    async def verify_fast(
        self,
        worktree_path: Path,
        *,
        base_ref: str = "HEAD",
    ) -> VerificationReport:
        """Stage-1 targeted worktree check: safety diff + py_compile + impacted pytest + prefix-cache + web build."""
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

        compile_ok, compile_err = await asyncio.to_thread(_py_compile_changed_files, wt, changed_files)
        if not compile_ok:
            failures.append(f"py_compile FAILED:\n{compile_err}")
            return VerificationReport(
                safety_diff_ok=True,
                pytest_ok=False,
                evals_ok=True,
                resources_ok=True,
                touches_overlay=touches_overlay,
                changed_files=changed_files,
                diff_stat=diff_stat,
                safety_violations=violations,
                summary="FAIL (stage1_fast: safety=PASS, py_compile=FAIL)",
                failure_tail="\n\n".join(failures),
            )

        pytest_ok = True
        pytest_mode = "PASS"
        async with self._get_verifier_semaphore():
            if self.run_pytest:
                impacted = resolve_impacted_tests(wt, changed_files)
                if impacted:
                    cmd = [self.python_executable, "-m", "pytest", "-q", "--tb=short", *impacted]
                    pytest_ok, pytest_tail = await self._run_check_subprocess(cmd, cwd=wt)
                    if not pytest_ok:
                        pytest_mode = "FAIL"
                        failures.append(f"Stage-1 fast pytest FAILED:\n{pytest_tail}")
                else:
                    pytest_ok = True
                    pytest_mode = "PASS:py_compile_only"

            touches_prompt_or_tools = any(
                f.lower() in ("core/brain.py", "core/self_model.py") or f.lower().startswith("core/tools/")
                for f in changed_files
            )
            if pytest_ok and touches_prompt_or_tools and (wt / "scripts" / "verify_v2_resources.py").is_file():
                pc_cmd = [
                    self.python_executable,
                    "-c",
                    (
                        "from pathlib import Path; "
                        "from scripts.verify_v2_resources import verify_prefix_cache_invariance; "
                        "r = verify_prefix_cache_invariance(Path('plugins.toml')); "
                        "assert r['passed'], r"
                    ),
                ]
                pc_ok, pc_tail = await self._run_check_subprocess(pc_cmd, cwd=wt)
                if not pc_ok:
                    pytest_ok = False
                    pytest_mode = "FAIL:prefix_cache"
                    failures.append(f"Prefix-cache invariance check FAILED:\n{pc_tail}")

            touches_web = any(f.lower().startswith("web/") for f in changed_files)
            if touches_web and (wt / "web" / "package.json").is_file():
                npm_cmd = ["cmd.exe", "/c", "npm", "run", "build"] if sys.platform == "win32" else ["npm", "run", "build"]
                web_ok, web_tail = await self._run_check_subprocess(npm_cmd, cwd=wt / "web")
                if not web_ok:
                    pytest_ok = False
                    pytest_mode = "FAIL:web_build"
                    failures.append(f"web npm run build FAILED:\n{web_tail}")

        passed_all = safety_ok and pytest_ok
        summary = f"{'PASS' if passed_all else 'FAIL'} (stage1_fast: safety={'PASS' if safety_ok else 'FAIL'}, pytest={pytest_mode})"
        return VerificationReport(
            safety_diff_ok=safety_ok,
            pytest_ok=pytest_ok,
            evals_ok=True,
            resources_ok=True,
            touches_overlay=touches_overlay,
            changed_files=changed_files,
            diff_stat=diff_stat,
            safety_violations=violations,
            summary=summary,
            failure_tail="\n\n".join(failures),
        )

    async def verify_full(
        self,
        worktree_path: Path,
        *,
        base_ref: str = "HEAD",
        force_live_resource_probe: bool = False,
    ) -> VerificationReport:
        """Stage-2 full gatekeeper verification."""
        return await self.verify(
            worktree_path,
            base_ref=base_ref,
            force_live_resource_probe=force_live_resource_probe,
        )

    async def _run_check_subprocess_with_rc(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
        unset_env: Sequence[str] = (),
    ) -> tuple[int, str]:
        env = build_subprocess_env(extra_env)
        for key in unset_env:
            env.pop(str(key), None)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=2 * 1024 * 1024,
            **hidden_window_creationflags(),
        )
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=self.check_timeout_s)
        except TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return -1, f"Command timed out after {self.check_timeout_s:.0f}s: {' '.join(cmd)}"

        output = (out_b or b"").decode("utf-8", errors="replace")
        rc = int(proc.returncode if proc.returncode is not None else -1)
        tail = sanitize_rsi_text(output[-12000:], max_len=12000)
        return rc, tail

    async def _run_check_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        extra_env: dict[str, str] | None = None,
        unset_env: Sequence[str] = (),
    ) -> tuple[bool, str]:
        rc, tail = await self._run_check_subprocess_with_rc(
            cmd,
            cwd=cwd,
            extra_env=extra_env,
            unset_env=unset_env,
        )
        return rc == 0, tail

    async def verify(
        self,
        worktree_path: Path,
        *,
        base_ref: str = "HEAD",
        force_live_resource_probe: bool = False,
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
        evals_ok = True
        resources_ok = True
        resources_skipped = False
        resources_skip_reason = ""
        resources_status = "PASS"
        async with self._get_verifier_semaphore():
            if self.run_pytest:
                pytest_ok, pytest_tail = await self._run_check_subprocess(
                    [self.python_executable, "-m", "pytest", "-v"],
                    cwd=wt,
                )
                if not pytest_ok:
                    failures.append(f"pytest -v FAILED:\n{pytest_tail}")

            touches_web = any(f.lower().startswith("web/") for f in changed_files)
            if touches_web and (wt / "web" / "package.json").is_file():
                npm_cmd = ["cmd.exe", "/c", "npm", "run", "build"] if sys.platform == "win32" else ["npm", "run", "build"]
                web_ok, web_tail = await self._run_check_subprocess(
                    npm_cmd,
                    cwd=wt / "web",
                )
                if not web_ok:
                    pytest_ok = False
                    failures.append(f"web npm run build FAILED:\n{web_tail}")

            if self.run_evals:
                evals_ok, evals_tail = await self._run_check_subprocess(
                    [self.python_executable, "-m", "evals.run_evals", "--mode", "offline"],
                    cwd=wt,
                )
                if not evals_ok:
                    failures.append(f"offline evals FAILED:\n{evals_tail}")

            if self.run_resources:
                v2_script = wt / "scripts" / "verify_v2_resources.py"
                if not force_live_resource_probe and not _requires_live_resource_probe(changed_files):
                    resources_ok = True
                    resources_skipped = True
                    resources_skip_reason = "scope_disjoint: no runtime/UI/sense/brain files modified"
                    resources_status = "SKIP:scope_disjoint"
                elif v2_script.is_file():
                    res_rc, res_tail = await self._run_check_subprocess_with_rc(
                        [self.python_executable, "scripts/verify_v2_resources.py"],
                        cwd=wt,
                        unset_env=(
                            "DESKTOP_FRIEND_EXTERNAL_OVERLAY",
                            "DESKTOP_FRIEND_WS_PORT",
                            "DESKTOP_FRIEND_BROWSER_BRIDGE_PORT",
                        ),
                    )
                    if res_rc == 0:
                        resources_ok = True
                        resources_status = "PASS"
                    elif res_rc == 77 and (skip_info := _parse_resource_skip_marker(res_tail)) is not None:
                        skip_code, skip_detail = skip_info
                        resources_ok = True
                        resources_skipped = True
                        resources_skip_reason = f"{skip_code}: {skip_detail}"
                        resources_status = f"SKIP:{skip_code}"
                    else:
                        resources_ok = False
                        resources_status = "FAIL"
                        failures.append(f"scripts/verify_v2_resources.py FAILED:\n{res_tail}")

        passed_all = safety_ok and pytest_ok and evals_ok and resources_ok
        summary_parts = [
            f"safety={'PASS' if safety_ok else 'FAIL'}",
            f"pytest={'PASS' if pytest_ok else 'FAIL'}",
            f"evals={'PASS' if evals_ok else 'FAIL'}",
            f"resources={resources_status}",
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
            resources_skipped=resources_skipped,
            resources_skip_reason=resources_skip_reason,
        )
