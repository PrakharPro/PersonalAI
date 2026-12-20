from __future__ import annotations

import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from core.tools.workspace import WorkspaceSecurityError

if TYPE_CHECKING:
    from core.projects.config import ProjectsConfig

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_SLUG_SAFE_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ProjectJailError(WorkspaceSecurityError):
    """Raised when a project root, name, or directory path is invalid or missing."""


def _is_inside_or_equal(candidate: Path, target_dir: Path) -> bool:
    cand = candidate.resolve(strict=False)
    targ = target_dir.resolve(strict=False)
    return cand == targ or cand.is_relative_to(targ)


def validate_project_root(
    alias: str,
    raw_path: Any,
    *,
    project_root: Path,
    rsi_worktrees_root: Path | None,
) -> tuple[Path | None, str | None]:
    """Validate a configured `[projects.roots]` entry; allows Dev Drives, junctions, and symlinks."""
    _ = project_root
    if isinstance(raw_path, bool) or not isinstance(raw_path, (str, Path)):
        return None, f"Project root '{alias}' must be a string path."

    raw_str = str(raw_path)
    if "\x00" in raw_str:
        return None, "Project root contains NUL byte."
    clean = raw_str.strip()
    if not clean:
        return None, "Project root path is empty."

    expanded = Path(os.path.expandvars(os.path.expanduser(clean)))
    resolved = expanded.resolve(strict=False)
    if not resolved.exists() or not resolved.is_dir():
        return None, f"Project root '{alias}' does not exist or is not a directory: {resolved}"

    if rsi_worktrees_root is not None:
        eff_wt = Path(rsi_worktrees_root).resolve(strict=False)
        if _is_inside_or_equal(resolved, eff_wt):
            return None, "Project root cannot sit inside the RSI worktrees directory."

    return resolved, None


class ProjectJail:
    """Flexible project path resolver supporting nested monorepo subpaths, direct paths, and symlinks/junctions."""

    def __init__(
        self,
        config: ProjectsConfig,
        *,
        project_root: Path,
        rsi_worktrees_root: Path | None = None,
    ) -> None:
        self._config = config
        self._project_root = Path(project_root).resolve(strict=False)
        self._rsi_worktrees_root = (
            Path(rsi_worktrees_root).resolve(strict=False) if rsi_worktrees_root is not None else None
        )
        self._roots: dict[str, Path] = {
            str(k).strip().lower(): Path(v).resolve(strict=False)
            for k, v in config.roots.items()
        }

    @property
    def roots(self) -> dict[str, Path]:
        return dict(self._roots)

    def validate_slug(self, name: str) -> str:
        """Validate a folder slug or nested relative subpath (e.g. `app` or `org/app`)."""
        if isinstance(name, bool) or not isinstance(name, str):
            raise ProjectJailError("Project name must be a string.")
        if "\x00" in name or ":" in name:
            raise ProjectJailError(f"Project name contains invalid characters: {name!r}")
        cleaned = name.strip().replace("\\", "/").strip("/")
        if not cleaned:
            raise ProjectJailError("Project name must not be empty.")
        segments = [seg.strip() for seg in cleaned.split("/") if seg.strip()]
        if not segments:
            raise ProjectJailError("Project name must not be empty.")
        for seg in segments:
            if seg in (".", ".."):
                raise ProjectJailError(f"Project name must not contain traversal segments: {name!r}")
            if seg.endswith((".", " ")):
                raise ProjectJailError(f"Project segment must not end with '.' or space: {name!r}")
            stem = seg.split(".", 1)[0].upper()
            if stem in _WINDOWS_RESERVED_NAMES:
                raise ProjectJailError(f"Project name uses reserved Windows device name: {name!r}")
            if _SLUG_SAFE_RE.fullmatch(seg) is None:
                raise ProjectJailError(
                    f"Project folder segment {seg!r} must match [A-Za-z0-9][A-Za-z0-9._-]{{0,127}}."
                )
        return "/".join(segments)

    def _check_alias(self, root_alias: str) -> str:
        alias = str(root_alias or "").strip().lower()
        if not alias:
            if not self._roots:
                raise ProjectJailError("No [projects.roots] configured.")
            raise ProjectJailError("Missing required project root alias.")
        if alias in self._config.rejected_roots:
            raise ProjectJailError(
                f"Configured project root '{alias}' was rejected: {self._config.rejected_roots[alias]}"
            )
        if alias not in self._roots:
            if not self._roots:
                raise ProjectJailError("No [projects.roots] configured.")
            known = ", ".join(sorted(self._roots.keys()))
            raise ProjectJailError(f"Unknown project root {root_alias!r}. Configured: {known}")
        return alias

    def _check_not_rsi_worktree(self, target: Path) -> None:
        if self._rsi_worktrees_root is not None and _is_inside_or_equal(target, self._rsi_worktrees_root):
            raise ProjectJailError(f"Project path cannot sit inside RSI worktrees directory: {target}")

    def resolve_new(self, root_alias: str, name: str) -> tuple[str, Path, Path]:
        alias = self._check_alias(root_alias)
        rel_subpath = self.validate_slug(name)
        root_path = self._roots[alias]
        if not root_path.exists() or not root_path.is_dir():
            raise ProjectJailError(f"Project root '{alias}' does not exist or is not a directory.")
        resolved = (root_path / rel_subpath).resolve(strict=False)
        if not resolved.is_relative_to(root_path.resolve(strict=False)):
            raise ProjectJailError(f"Project path escapes root '{alias}': {resolved}")
        self._check_not_rsi_worktree(resolved)
        return alias, root_path, resolved

    def resolve_existing(self, root_alias: str, slug: str) -> tuple[str, Path, Path]:
        alias, root_path, resolved = self.resolve_new(root_alias, slug)
        if not resolved.exists() or not resolved.is_dir():
            raise ProjectJailError(f"Existing project path does not exist or is not a directory: {resolved}")
        return alias, root_path, resolved

    def resolve_direct_path(self, abs_path: str | Path) -> tuple[str, Path, Path, str]:
        """Resolve any absolute or '~'-prefixed directory path on disk."""
        raw = str(abs_path or "").strip()
        if not raw or "\x00" in raw:
            raise ProjectJailError("Invalid project directory path.")
        expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not expanded.is_absolute():
            raise ProjectJailError(f"abs_path must be an absolute or '~'-prefixed path: {raw!r}")
        resolved = expanded.resolve(strict=False)
        self._check_not_rsi_worktree(resolved)
        slug = resolved.name or "project"
        return "direct", resolved.parent, resolved, slug

    def revalidate(self, abs_path: Path, root_alias: str) -> Path:
        target = Path(os.path.expandvars(os.path.expanduser(str(abs_path))))
        if not target.exists() or not target.is_dir():
            raise ProjectJailError(f"Project directory does not exist or is not a directory: {target}")
        resolved = target.resolve(strict=True)
        self._check_not_rsi_worktree(resolved)
        alias = str(root_alias or "").strip().lower()
        if alias and alias != "direct" and alias in self._roots:
            root_resolved = self._roots[alias].resolve(strict=False)
            if not resolved.is_relative_to(root_resolved):
                raise ProjectJailError(f"Project directory escaped root '{alias}': {resolved}")
        return resolved
