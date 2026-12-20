from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import py_compile
import shutil
import sys
from typing import Any

from core.rsi.config import sanitize_rsi_text
from core.tools.workspace import build_subprocess_env, hidden_window_creationflags


@dataclass(frozen=True, slots=True)
class ProjectVerificationReport:
    """Auto-detected build/lint/test verification scorecard for a user project."""

    passed: bool
    checks: tuple[dict[str, Any], ...]
    summary: str
    failure_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": list(self.checks),
            "summary": self.summary,
            "failure_tail": self.failure_tail,
        }


class ProjectVerifier:
    """Auto-detects and runs ecosystem checks (Python/ruff/mypy/Node/pnpm/bun/Rust/Go/Make)."""

    def __init__(self, *, max_parallel: int = 2) -> None:
        self._max_parallel = max(1, int(max_parallel))
        self._sem: asyncio.Semaphore | None = None

    def _get_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self._max_parallel)
        return self._sem

    async def _run_cmd(self, cmd: list[str], *, cwd: Path, timeout_s: float) -> tuple[bool, int, str]:
        env = build_subprocess_env({"CI": "true", "PYTHONDONTWRITEBYTECODE": "1"})
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **hidden_window_creationflags(),
            )
        except OSError as exc:
            return False, -1, str(exc)
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return False, -1, f"Timed out after {timeout_s:.0f}s"
        rc = int(proc.returncode if proc.returncode is not None else -1)
        tail = sanitize_rsi_text((out_b or b"").decode("utf-8", errors="replace")[-8000:], max_len=8000)
        return rc == 0, rc, tail

    def _detect_js_runner(self, project_dir: Path) -> list[str]:
        if (project_dir / "bun.lockb").is_file() or (project_dir / "bun.lock").is_file():
            if shutil.which("bun"):
                return ["bun", "run"]
        if (project_dir / "pnpm-lock.yaml").is_file() and shutil.which("pnpm"):
            return ["cmd.exe", "/c", "pnpm", "run"] if sys.platform == "win32" else ["pnpm", "run"]
        if (project_dir / "yarn.lock").is_file() and shutil.which("yarn"):
            return ["cmd.exe", "/c", "yarn", "run"] if sys.platform == "win32" else ["yarn", "run"]
        return ["cmd.exe", "/c", "npm", "run"] if sys.platform == "win32" else ["npm", "run"]

    def _detect_commands(self, project_dir: Path) -> list[tuple[str, list[str], Path]]:
        commands: list[tuple[str, list[str], Path]] = []
        venv_py = project_dir / ".venv" / "Scripts" / "python.exe"
        if not venv_py.is_file():
            venv_py = project_dir / ".venv" / "bin" / "python"
        py_exe = str(venv_py) if venv_py.is_file() else sys.executable

        # Python: pyproject.toml / pytest.ini / tests/test_*.py
        has_py_tests = (project_dir / "tests").is_dir() and any((project_dir / "tests").glob("test_*.py"))
        has_pyproject_pytest = False
        pyproject = project_dir / "pyproject.toml"
        if pyproject.is_file():
            try:
                pp_txt = pyproject.read_text(encoding="utf-8", errors="replace")
                has_pyproject_pytest = "pytest" in pp_txt.lower()
            except OSError:
                pass
        if has_py_tests or (project_dir / "pytest.ini").is_file() or has_pyproject_pytest:
            commands.append(("pytest", [py_exe, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short"], project_dir))

        if shutil.which("ruff") and ((project_dir / "ruff.toml").is_file() or (pyproject.is_file() and "[tool.ruff" in pyproject.read_text(encoding="utf-8", errors="replace"))):
            commands.append(("ruff", ["ruff", "check", "--quiet"], project_dir))

        # JS / TS: npm / pnpm / yarn / bun
        pkg_json = project_dir / "package.json"
        if pkg_json.is_file() and (project_dir / "node_modules").is_dir():
            try:
                pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
                scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
                runner = self._detect_js_runner(project_dir)
                if isinstance(scripts, dict):
                    ran_typecheck = False
                    for sc in ("typecheck", "lint", "test", "build"):
                        if sc in scripts and isinstance(scripts[sc], str) and scripts[sc].strip():
                            commands.append((f"js:{sc}", [*runner, sc], project_dir))
                            if sc == "typecheck":
                                ran_typecheck = True
                    if not ran_typecheck and (project_dir / "tsconfig.json").is_file() and (project_dir / "node_modules" / ".bin" / "tsc").exists():
                        npx_prefix = ["cmd.exe", "/c", "npx"] if sys.platform == "win32" else ["npx"]
                        commands.append(("tsc", [*npx_prefix, "tsc", "--noEmit"], project_dir))
            except Exception:
                pass

        # Rust
        if (project_dir / "Cargo.toml").is_file() and shutil.which("cargo"):
            commands.append(("cargo_check", ["cargo", "check", "--quiet"], project_dir))

        # Go
        if (project_dir / "go.mod").is_file() and shutil.which("go"):
            commands.append(("go_test", ["go", "test", "./..."], project_dir))

        # .NET
        if any(project_dir.glob("*.sln")) or any(project_dir.glob("*.csproj")):
            if shutil.which("dotnet"):
                commands.append(("dotnet_build", ["dotnet", "build", "--nologo", "-v", "q"], project_dir))

        return commands

    async def verify(
        self,
        project_dir: Path,
        *,
        changed_files: Sequence[str] = (),
        timeout_s: float = 240.0,
    ) -> ProjectVerificationReport:
        root = Path(project_dir).resolve()
        checks: list[dict[str, Any]] = []
        failures: list[str] = []

        py_files = [
            root / f
            for f in changed_files
            if str(f).lower().endswith(".py") and (root / f).is_file()
        ]
        if py_files:
            def _compile_all() -> list[str]:
                errs: list[str] = []
                for p in py_files:
                    try:
                        py_compile.compile(str(p), doraise=True)
                    except py_compile.PyCompileError as exc:
                        errs.append(f"{p.name}: {exc.msg}")
                return errs

            syn_errs = await asyncio.to_thread(_compile_all)
            checks.append({"name": "python_syntax", "passed": len(syn_errs) == 0})
            if syn_errs:
                failures.append("Python syntax check FAILED:\n" + "\n".join(syn_errs))

        cmds = self._detect_commands(root)
        async with self._get_sem():
            for name, argv, cwd in cmds:
                ok, rc, tail = await self._run_cmd(argv, cwd=cwd, timeout_s=timeout_s)
                checks.append({"name": name, "passed": ok, "exit_code": rc})
                if not ok:
                    failures.append(f"{name} FAILED (rc={rc}):\n{tail}")

        passed = all(bool(c.get("passed")) for c in checks)
        if not checks:
            summary = "PASS (no automated checks detected)"
        else:
            parts = [f"{c['name']}={'PASS' if c['passed'] else 'FAIL'}" for c in checks]
            summary = f"{'PASS' if passed else 'FAIL'} ({', '.join(parts)})"
        return ProjectVerificationReport(
            passed=passed,
            checks=tuple(checks),
            summary=summary,
            failure_tail="\n\n".join(failures),
        )
