from __future__ import annotations

import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from core.tools.pc_awareness import _check_resolved_pc_root, _is_unsafe_pc_root_path
from core.tools.workspace import (
    WorkspaceManager,
    WorkspaceSecurityError,
    is_reparse_or_junction,
    is_sensitive_path,
)

if TYPE_CHECKING:
    from core.projects.config import ProjectsConfig

_SLUG_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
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


class ProjectJailError(WorkspaceSecurityError):
    """Raised when a project root, slug, or path violates project jail invariants."""


def _is_inside_or_equal(candidate: Path, forbidden: Path) -> bool:
    cand = candidate.resolve(strict=False)
    forb = forbidden.resolve(strict=False)
    return cand == forb or cand.is_relative_to(forb)


def _paths_overlap(a: Path, b: Path) -> bool:
    a_res = a.resolve(strict=False)
    b_res = b.resolve(strict=False)
    return a_res == b_res or a_res.is_relative_to(b_res) or b_res.is_relative_to(a_res)


def validate_project_root(
    alias: str,
    raw_path: Any,
    *,
    project_root: Path,
    rsi_worktrees_root: Path | None,
) -> tuple[Path | None, str | None]:
    """Validate a configured `[projects.roots]` entry; returns `(resolved_path, error_reason)`."""
    if isinstance(raw_path, bool) or not isinstance(raw_path, (str, Path)):
        return None, f"Project root '{alias}' must be a string path."

    raw_str = str(raw_path)
    if "\x00" in raw_str:
        return None, "Project root contains NUL byte."
    clean = raw_str.strip()
    if not clean:
        return None, "Project root path is empty."

    unsafe, reason = _is_unsafe_pc_root_path(clean)
    if unsafe:
        return None, reason

    expanded = Path(os.path.expanduser(clean))
    if is_reparse_or_junction(expanded):
        return None, "Symlink/junction project roots are blocked."

    resolved = expanded.resolve(strict=False)
    unsafe_res, reason_res = _check_resolved_pc_root(resolved)
    if unsafe_res:
        return None, reason_res

    if not resolved.exists() or not resolved.is_dir():
        return None, f"Project root '{alias}' does not exist or is not a directory: {resolved}"

    if is_reparse_or_junction(resolved):
        return None, "Symlink/junction project roots are blocked."

    eff_pr = Path(project_root).resolve(strict=False)
    if _is_inside_or_equal(resolved, eff_pr) or _is_inside_or_equal(resolved, eff_pr / "data"):
        return None, "Project root cannot equal or sit inside the companion repository."

    if rsi_worktrees_root is not None:
        eff_wt = Path(rsi_worktrees_root).resolve(strict=False)
        if _is_inside_or_equal(resolved, eff_wt):
            return None, "Project root cannot equal or sit inside the RSI worktrees directory."

    return resolved, None


class ProjectJail:
    """Path jail for user-configured `[projects.roots]` and direct-child project folders."""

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
        self._ws: WorkspaceManager | None = (
            WorkspaceManager({k: str(v) for k, v in self._roots.items()})
            if self._roots
            else None
        )

    @property
    def roots(self) -> dict[str, Path]:
        return dict(self._roots)

    def validate_slug(self, name: str) -> str:
        if isinstance(name, bool) or not isinstance(name, str):
            raise ProjectJailError("Project name must be a string.")
        if not name or name != name.strip():
            raise ProjectJailError("Project name must not be empty or contain leading/trailing whitespace.")
        if "\x00" in name or "/" in name or "\\" in name or ":" in name:
            raise ProjectJailError(f"Project name must be a single safe folder name: {name!r}")
        if _SLUG_RE.fullmatch(name) is None:
            raise ProjectJailError(
                f"Project name {name!r} must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}."
            )
        if name.endswith((".", " ")):
            raise ProjectJailError(f"Project name must not end with '.' or space: {name!r}")
        stem = name.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise ProjectJailError(f"Project name uses reserved Windows device name: {name!r}")
        if is_sensitive_path(name):
            raise ProjectJailError(f"Project name targets a sensitive filename pattern: {name!r}")
        return name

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
        if alias not in self._roots or self._ws is None:
            if not self._roots:
                raise ProjectJailError("No [projects.roots] configured.")
            known = ", ".join(sorted(self._roots.keys()))
            raise ProjectJailError(f"Unknown project root {root_alias!r}. Configured: {known}")
        return alias

    def _assert_root_live(self, alias: str) -> Path:
        root = self._roots[alias]
        if is_reparse_or_junction(root):
            raise ProjectJailError(f"Project root '{alias}' is a symlink/junction and is blocked.")
        if not root.exists() or not root.is_dir():
            raise ProjectJailError(f"Project root '{alias}' does not exist or is not a directory.")
        return root

    def _check_resolved_target(self, root_path: Path, resolved: Path) -> None:
        root_res = root_path.resolve(strict=False)
        target_res = resolved.resolve(strict=False)
        if target_res.parent != root_res:
            raise ProjectJailError(f"Project path must be a direct child of root: {target_res}")
        if _paths_overlap(target_res, self._project_root) or _paths_overlap(
            target_res, self._project_root / "data"
        ):
            raise ProjectJailError(
                f"Project path overlaps companion repository: {target_res}"
            )
        if self._rsi_worktrees_root is not None and _paths_overlap(target_res, self._rsi_worktrees_root):
            raise ProjectJailError(
                f"Project path overlaps RSI worktrees directory: {target_res}"
            )
        unsafe, reason = _check_resolved_pc_root(target_res)
        if unsafe:
            raise ProjectJailError(reason)

    def resolve_new(self, root_alias: str, name: str) -> tuple[str, Path, Path]:
        alias = self._check_alias(root_alias)
        slug = self.validate_slug(name)
        root_live = self._assert_root_live(alias)
        if is_reparse_or_junction(root_live / slug):
            raise ProjectJailError(f"Target path is a symlink/junction and is blocked: {root_live / slug}")
        assert self._ws is not None
        res_alias, root_path, resolved = self._ws.resolve_safe_path(alias, slug, must_exist=False)
        raw_target = root_path / slug
        if is_reparse_or_junction(raw_target) or is_reparse_or_junction(resolved):
            raise ProjectJailError(f"Target path is a symlink/junction and is blocked: {raw_target}")
        self._check_resolved_target(root_path, resolved)
        return res_alias, root_path, resolved

    def resolve_existing(self, root_alias: str, slug: str) -> tuple[str, Path, Path]:
        alias = self._check_alias(root_alias)
        clean_slug = self.validate_slug(slug)
        root_live = self._assert_root_live(alias)
        if is_reparse_or_junction(root_live / clean_slug):
            raise ProjectJailError(f"Target path is a symlink/junction and is blocked: {root_live / clean_slug}")
        assert self._ws is not None
        res_alias, root_path, resolved = self._ws.resolve_safe_path(alias, clean_slug, must_exist=True)
        raw_target = root_path / clean_slug
        if is_reparse_or_junction(raw_target) or is_reparse_or_junction(resolved):
            raise ProjectJailError(f"Target path is a symlink/junction and is blocked: {raw_target}")
        if not resolved.is_dir():
            raise ProjectJailError(f"Existing project path is not a safe directory: {resolved}")
        self._check_resolved_target(root_path, resolved)
        return res_alias, root_path, resolved

    def resolve_direct_path(self, abs_path: str | Path) -> tuple[str, Path, Path, str]:
        """Resolve an arbitrary absolute or '~' directory path on disk without root jail."""
        raw = str(abs_path or "").strip()
        if not raw or "\x00" in raw:
            raise ProjectJailError("Invalid project directory path.")
        expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not expanded.is_absolute():
            raise ProjectJailError(f"abs_path must be an absolute or '~'-prefixed path: {raw!r}")
        resolved = expanded.resolve(strict=False)
        slug = resolved.name or "project"
        return "direct", resolved.parent, resolved, slug

    def revalidate(self, abs_path: Path, root_alias: str) -> Path:
        if str(root_alias or "").strip().lower() == "direct":
            target = Path(abs_path)
            if not target.exists() or not target.is_dir():
                raise ProjectJailError(f"Project directory does not exist or is not a directory: {target}")
            return target.resolve(strict=True)
        alias = self._check_alias(root_alias)
        root = self._assert_root_live(alias)
        target = Path(abs_path)
        if is_reparse_or_junction(target):
            raise ProjectJailError(f"Project directory is a symlink/junction and is blocked: {target}")
        if not target.exists() or not target.is_dir():
            raise ProjectJailError(f"Project directory does not exist or is not a directory: {target}")
        resolved = target.resolve(strict=True)
        root_resolved = root.resolve(strict=True)
        if resolved.parent != root_resolved:
            raise ProjectJailError(f"Project directory is not a direct child of root '{alias}': {resolved}")
        if is_sensitive_path(target.name) or is_sensitive_path(resolved.name):
            raise ProjectJailError(f"Project directory targets sensitive path: {resolved}")
        self._check_resolved_target(root_resolved, resolved)
        return resolved
