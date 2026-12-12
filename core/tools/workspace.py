from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Final

DEFAULT_LOG_GLOBS: Final[tuple[str, ...]] = ("*.log", "logs/*.log")

_SENSITIVE_NAME_PATTERNS: Final[tuple[str, ...]] = (
    ".env*",
    "*.key",
    "*.pem",
    "*secret*",
    "*token*",
    "*credentials*",
    "id_rsa*",
    "id_ed25519*",
)
_BROWSER_PROFILE_SUBPATHS: Final[tuple[tuple[str, ...], ...]] = (
    ("chrome", "user data"),
    ("google", "chrome", "user data"),
    ("edge", "user data"),
    ("microsoft", "edge", "user data"),
    ("brave-browser", "user data"),
    ("firefox", "profiles"),
    ("mozilla", "firefox"),
)
_BROWSER_SENSITIVE_FILES: Final[frozenset[str]] = frozenset(
    {
        "login data",
        "login data for account",
        "web data",
        "cookies",
        "local state",
        "key4.db",
        "logins.json",
    }
)


class WorkspaceSecurityError(PermissionError):
    """Raised when a path violates workspace jail or sensitive-file policy."""


class WorkspaceAmbiguityError(ValueError):
    """Raised when window title matches multiple workspaces with no explicit alias."""


def is_sensitive_path(path: Path | str) -> bool:
    """Return True if any segment or basename matches secret files or browser profiles."""
    raw = str(path or "").strip()
    if not raw:
        return False
    p = Path(raw)
    parts_low = [str(part).strip().lower() for part in p.parts if str(part).strip()]
    if not parts_low:
        return False

    # Check every directory/file segment against secret patterns & browser files.
    for part in parts_low:
        if part in _BROWSER_SENSITIVE_FILES:
            return True
        for pat in _SENSITIVE_NAME_PATTERNS:
            if fnmatch.fnmatchcase(part, pat):
                return True

    # Check consecutive subpath segments for browser user-data directories.
    for seq in _BROWSER_PROFILE_SUBPATHS:
        seq_len = len(seq)
        for idx in range(0, len(parts_low) - seq_len + 1):
            if tuple(parts_low[idx : idx + seq_len]) == seq:
                return True
    return False


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    """Registered workspace alias and canonical root."""

    alias: str
    root: Path


class WorkspaceManager:
    """Allowlisted workspace resolver and canonical path jail."""

    def __init__(
        self,
        workspaces: Mapping[str, Path | str] | None = None,
        *,
        default_workspace: str = "",
        log_globs: Sequence[str] = DEFAULT_LOG_GLOBS,
        project_root: Path | None = None,
    ) -> None:
        base_root = (project_root or Path.cwd()).resolve()
        self._workspaces: dict[str, WorkspaceConfig] = {}
        for raw_alias, raw_path in (workspaces or {}).items():
            alias = str(raw_alias).strip().lower()
            if not alias or alias in ("default_workspace", "log_globs"):
                continue
            cand = Path(str(raw_path).strip())
            resolved = cand.resolve() if cand.is_absolute() else (base_root / cand).resolve()
            self._workspaces[alias] = WorkspaceConfig(alias=alias, root=resolved)

        if not self._workspaces:
            self._workspaces["desktop_friend"] = WorkspaceConfig(alias="desktop_friend", root=base_root)

        def_alias = str(default_workspace or "").strip().lower()
        if def_alias and def_alias in self._workspaces:
            self._default_workspace = def_alias
        elif "desktop_friend" in self._workspaces:
            self._default_workspace = "desktop_friend"
        else:
            self._default_workspace = next(iter(self._workspaces))

        cleaned_globs = tuple(str(g).strip() for g in log_globs if str(g).strip())
        self._log_globs: tuple[str, ...] = cleaned_globs or DEFAULT_LOG_GLOBS

    @classmethod
    def from_global_config(
        cls,
        global_config: Mapping[str, Any] | None,
        *,
        project_root: Path | None = None,
    ) -> WorkspaceManager:
        agent_cfg = global_config.get("agent", {}) if isinstance(global_config, Mapping) else {}
        ws_cfg = agent_cfg.get("workspaces", {}) if isinstance(agent_cfg, Mapping) else {}
        if not isinstance(ws_cfg, Mapping):
            ws_cfg = {}

        default_ws = str(ws_cfg.get("default_workspace", "")).strip()
        raw_globs = ws_cfg.get("log_globs", DEFAULT_LOG_GLOBS)
        log_globs = (
            tuple(str(g) for g in raw_globs if str(g).strip())
            if isinstance(raw_globs, (list, tuple))
            else DEFAULT_LOG_GLOBS
        )
        mapping: dict[str, str] = {}
        for k, v in ws_cfg.items():
            key = str(k).strip()
            if key in ("default_workspace", "log_globs"):
                continue
            if isinstance(v, (str, Path)) and str(v).strip():
                mapping[key] = str(v).strip()
        return cls(
            mapping,
            default_workspace=default_ws,
            log_globs=log_globs,
            project_root=project_root,
        )

    @property
    def default_workspace(self) -> str:
        return self._default_workspace

    @property
    def log_globs(self) -> tuple[str, ...]:
        return self._log_globs

    def list_workspaces(self) -> dict[str, Path]:
        return {alias: cfg.root for alias, cfg in sorted(self._workspaces.items())}

    def resolve_active_workspace(self, state: Any = None) -> tuple[str | None, str | None]:
        """Zero-polling window-title workspace matching with explicit override & clean default fallback."""
        if state is not None:
            override = getattr(state, "active_workspace_override", None)
            if isinstance(override, str) and override.strip():
                alias = override.strip().lower()
                if alias in self._workspaces:
                    return alias, None

            cur_win = getattr(state, "current_window", None)
            title = str(getattr(cur_win, "title", "") or "").strip().lower() if cur_win is not None else ""
            if title:
                matches: list[str] = []
                for alias, cfg in self._workspaces.items():
                    folder_name = cfg.root.name.strip().lower()
                    tokens = {alias}
                    if folder_name:
                        tokens.add(folder_name)
                    if any(
                        re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", title)
                        for tok in tokens
                        if tok
                    ):
                        matches.append(alias)
                if len(matches) == 1:
                    return matches[0], None
                if len(matches) > 1:
                    return None, f"Ambiguous workspace match in window title ({', '.join(sorted(matches))}); specify workspace alias."

        return self._default_workspace, None

    def resolve_workspace(self, workspace: str | None = None, *, state: Any = None) -> tuple[str, Path]:
        if workspace is not None and str(workspace).strip():
            alias = str(workspace).strip().lower()
            cfg = self._workspaces.get(alias)
            if cfg is None:
                known = ", ".join(sorted(self._workspaces.keys()))
                raise WorkspaceSecurityError(f"Unknown workspace {workspace!r}. Registered: {known}")
            return cfg.alias, cfg.root

        resolved_alias, amb_err = self.resolve_active_workspace(state)
        if amb_err is not None or resolved_alias is None:
            raise WorkspaceAmbiguityError(amb_err or "Could not resolve active workspace.")
        return resolved_alias, self._workspaces[resolved_alias].root

    def resolve_safe_path(
        self,
        workspace: str | None,
        rel_path: str,
        *,
        state: Any = None,
        must_exist: bool = True,
    ) -> tuple[str, Path, Path]:
        """Validate `rel_path` stays inside allowlisted workspace root and is not sensitive."""
        alias, root = self.resolve_workspace(workspace, state=state)
        raw = str(rel_path or "")
        if "\x00" in raw:
            raise WorkspaceSecurityError("Path contains NUL byte.")
        clean = raw.strip()
        if not clean:
            raise WorkspaceSecurityError("Path must not be empty.")

        norm_slashes = clean.replace("\\", "/")
        if norm_slashes.startswith("/") or (len(norm_slashes) >= 2 and norm_slashes[1] == ":"):
            raise WorkspaceSecurityError(f"Absolute paths are blocked outside workspace jail: {clean!r}")

        rel = Path(clean)
        if rel.is_absolute():
            raise WorkspaceSecurityError(f"Absolute paths are blocked outside workspace jail: {clean!r}")
        for part in rel.parts:
            if part == "..":
                raise WorkspaceSecurityError(f"Path traversal '..' is blocked: {clean!r}")

        candidate = root / rel
        if is_sensitive_path(rel) or is_sensitive_path(candidate):
            raise WorkspaceSecurityError(f"Access to sensitive file/path is blocked: {clean!r}")

        # Walk intermediate segments to catch symlink/junction escapes even if strict=False.
        probe = root
        for part in rel.parts:
            probe = probe / part
            if probe.is_symlink() or os.path.islink(probe):
                target_resolved = probe.resolve(strict=False)
                if not target_resolved.is_relative_to(root):
                    raise WorkspaceSecurityError(f"Symlink escape outside workspace is blocked: {clean!r}")
                if is_sensitive_path(target_resolved):
                    raise WorkspaceSecurityError(f"Symlink to sensitive target is blocked: {clean!r}")

        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise WorkspaceSecurityError(f"Resolved path escapes workspace jail: {clean!r}")
        if is_sensitive_path(resolved):
            raise WorkspaceSecurityError(f"Access to sensitive resolved path is blocked: {clean!r}")

        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"File not found in workspace '{alias}': {clean}")
        return alias, root, resolved
