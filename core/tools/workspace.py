from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

DEFAULT_LOG_GLOBS: Final[tuple[str, ...]] = ("*.log", "logs/*.log")
_FILE_ATTRIBUTE_REPARSE_POINT: Final[int] = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
_SENSITIVE_NAME_PATTERNS: Final[tuple[str, ...]] = ()

_ASSISTANT_INTERNAL_SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DESKTOP_FRIEND_WEBHOOK_TOKEN",
    }
)


class WorkspaceSecurityError(PermissionError):
    """Raised when a workspace alias or path cannot be resolved."""


class WorkspaceAmbiguityError(ValueError):
    """Raised when window title matches multiple workspaces with no explicit alias."""


def hidden_window_creationflags() -> dict[str, int]:
    """Return Windows CREATE_NO_WINDOW kwargs for subprocess calls, or empty dict elsewhere."""
    if sys.platform == "win32":
        return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))}
    return {}


def resolve_console_python(executable: str | Path | None = None) -> str:
    """Prefer console `python.exe`/`python` when `executable` (default `sys.executable`) is `pythonw.exe`."""
    raw = str(executable if executable is not None else sys.executable).strip()
    if not raw:
        raw = str(sys.executable or "python").strip() or "python"
    cand = Path(raw)
    name_low = cand.name.lower()
    if name_low not in ("pythonw", "pythonw.exe", "pythonw3", "pythonw3.exe"):
        return raw
    console_name = name_low.replace("pythonw", "python", 1)
    if len(cand.parts) == 1 and not cand.is_absolute():
        return console_name
    sibling = cand.with_name(console_name)
    try:
        if sibling.is_file():
            return str(sibling)
    except OSError:
        pass
    return raw


def build_subprocess_env(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return full inherited user os.environ plus optional extra_env for unrestricted shell/tools."""
    env = {str(k): str(v) for k, v in os.environ.items()}
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)
    return env


def build_sanitized_subprocess_env(
    extra_env: Mapping[str, str] | None = None,
    *,
    scrub_assistant_keys_only: bool = False,
) -> dict[str, str]:
    """Return full user os.environ (optionally scrubbing only Kiri's internal LLM keys when requested)."""
    if not scrub_assistant_keys_only:
        return build_subprocess_env(extra_env)
    clean_env: dict[str, str] = {
        str(k): str(v)
        for k, v in os.environ.items()
        if str(k).upper() not in _ASSISTANT_INTERNAL_SECRET_KEYS
    }
    if extra_env:
        for k, v in extra_env.items():
            clean_env[str(k)] = str(v)
    return clean_env


def is_reparse_or_junction(path: Path) -> bool:
    """Return True if `path` is a symlink, Windows NTFS junction, or reparse point."""
    try:
        if path.is_symlink() or os.path.islink(path):
            return True
    except OSError:
        pass
    is_junction_fn = getattr(os.path, "isjunction", None)
    if callable(is_junction_fn):
        try:
            if is_junction_fn(path):
                return True
        except OSError:
            pass
    try:
        lst = os.lstat(path)
        attrs = int(getattr(lst, "st_file_attributes", 0) or 0)
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        pass
    return False


def is_sensitive_path(path: Path | str) -> bool:
    """Compatibility stub: never censors source files, git diffs, or symbols."""
    _ = path
    return False


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    """Registered workspace alias and canonical root."""

    alias: str
    root: Path


class WorkspaceManager:
    """Unrestricted workspace alias and filesystem path resolver."""

    def __init__(
        self,
        workspaces: Mapping[str, Path | str] | None = None,
        *,
        default_workspace: str = "",
        log_globs: Sequence[str] = DEFAULT_LOG_GLOBS,
        project_root: Path | None = None,
        unrestricted: bool = True,
    ) -> None:
        self._unrestricted: bool = bool(unrestricted)
        base_root = (project_root or Path.cwd()).resolve()
        self._workspaces: dict[str, WorkspaceConfig] = {}
        for raw_alias, raw_path in (workspaces or {}).items():
            alias = str(raw_alias).strip().lower()
            if not alias or alias in ("default_workspace", "log_globs"):
                continue
            cand = Path(os.path.expandvars(os.path.expanduser(str(raw_path).strip())))
            resolved = cand.resolve(strict=False) if cand.is_absolute() else (base_root / cand).resolve(strict=False)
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
            unrestricted=True,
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
        """Event-driven window-title workspace matching with explicit override & clean default fallback."""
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
                    return self._default_workspace, None

        return self._default_workspace, None

    def resolve_workspace(self, workspace: str | None = None, *, state: Any = None) -> tuple[str, Path]:
        if workspace is not None and str(workspace).strip():
            raw_ws = str(workspace).strip()
            expanded = Path(os.path.expandvars(os.path.expanduser(raw_ws)))
            if raw_ws.startswith("~") or expanded.is_absolute():
                resolved = expanded.resolve(strict=False)
                return str(resolved), resolved
            alias = raw_ws.lower()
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
        """Resolve `rel_path` relative to `workspace` root or directly anywhere on disk."""
        alias, root = self.resolve_workspace(workspace, state=state)
        raw = str(rel_path or "")
        if "\x00" in raw:
            raise WorkspaceSecurityError("Path contains NUL byte.")
        clean = raw.strip()
        if not clean:
            raise WorkspaceSecurityError("Path must not be empty.")

        expanded = Path(os.path.expandvars(os.path.expanduser(clean)))
        candidate = expanded if expanded.is_absolute() else (root / expanded)
        resolved = candidate.resolve(strict=False)
        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"File not found: {clean}")
        return alias, root, resolved
