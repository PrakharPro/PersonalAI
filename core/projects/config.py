from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Literal

from core.rsi.config import RSIConfig, _parse_cap_int

logger = logging.getLogger(__name__)

_POLICY_ENTRY_RE: re.Pattern[str] = re.compile(
    r"^(command|read_url|read_file|write_file)\(.{1,200}\)$"
)
_DEFAULT_MIN_AGY_VERSION: tuple[int, int, int] = (1, 5, 30)


def _parse_policy_entries(raw: Any, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, str):
            logger.warning("Dropping invalid %s entry (non-string): %r", field_name, item)
            continue
        if any(ch in item for ch in ("\x00", "\n", "\r")):
            logger.warning("Dropping invalid %s entry (control char): %r", field_name, item)
            continue
        cleaned = item.strip()
        if not cleaned or _POLICY_ENTRY_RE.fullmatch(cleaned) is None:
            logger.warning("Dropping invalid %s entry: %r", field_name, item)
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _parse_version_tuple(raw: Any, default: tuple[int, int, int] = _DEFAULT_MIN_AGY_VERSION) -> tuple[int, int, int]:
    if isinstance(raw, (tuple, list)) and len(raw) >= 3:
        try:
            vals = tuple(max(0, int(raw[i])) for i in range(3))
            if not any(isinstance(raw[i], bool) for i in range(3)):
                return (vals[0], vals[1], vals[2])
        except (TypeError, ValueError):
            return default
    if isinstance(raw, str):
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", raw.strip())
        if m is not None:
            return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return default


def _parse_pos_int(raw: Any, default: int, *, minimum: int = 1) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, val)


def _parse_min_float(raw: Any, default: float, *, minimum: float = 5.0) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if val != val:  # NaN
        return default
    return max(minimum, val)


@dataclass(frozen=True, slots=True)
class ProjectPolicyConfig:
    """Per-project permission policy toggles from `[projects.policy]`."""

    allow_test_commands: bool = False
    allow_web_read: bool = False
    extra_allow: tuple[str, ...] = ()
    extra_deny: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> ProjectPolicyConfig:
        raw = dict(cfg or {})
        return cls(
            allow_test_commands=bool(raw.get("allow_test_commands", False)),
            allow_web_read=bool(raw.get("allow_web_read", False)),
            extra_allow=_parse_policy_entries(raw.get("extra_allow"), field_name="extra_allow"),
            extra_deny=_parse_policy_entries(raw.get("extra_deny"), field_name="extra_deny"),
        )


@dataclass(frozen=True, slots=True)
class ProjectsConfig:
    """Validated configuration for `[projects]`, `[projects.roots]`, and `[projects.policy]`."""

    enabled: bool = True
    transport: Literal["stream", "acp"] = "stream"
    roots: Mapping[str, Path] = field(default_factory=dict)
    rejected_roots: Mapping[str, str] = field(default_factory=dict)
    default_root: str = ""
    default_mode: Literal["plan", "accept-edits", "auto"] = "accept-edits"
    allow_auto_mode: bool = False
    max_concurrent_runs: int = 1
    max_project_runs_per_day: int = -1
    exclusive_with_rsi: bool = True
    turn_timeout_s: float = 1800.0
    agy_binary: str = ""
    agy_model: str = ""
    min_agy_version: tuple[int, int, int] = _DEFAULT_MIN_AGY_VERSION
    bootstrap_readme: bool = True
    bootstrap_gitignore: bool = True
    bootstrap_git_init: bool = True
    capture_agy_log: bool = True
    enable_native_fallback: bool = True
    auto_verify: bool = True
    max_worktrees_per_project: int = 5
    policy: ProjectPolicyConfig = field(default_factory=ProjectPolicyConfig)

    @classmethod
    def from_global_config(
        cls,
        cfg: Mapping[str, Any] | None,
        *,
        rsi_cfg: RSIConfig | None = None,
        project_root: Path | None = None,
        rsi_worktrees_root: Path | None = None,
    ) -> ProjectsConfig:
        from core.projects.jail import validate_project_root

        eff_project_root = (
            Path(__file__).resolve().parents[2]
            if project_root is None
            else Path(project_root).resolve(strict=False)
        )

        if rsi_worktrees_root is not None:
            eff_rsi_wt: Path | None = Path(rsi_worktrees_root).resolve(strict=False)
        else:
            eff_rsi = rsi_cfg
            if eff_rsi is None and isinstance(cfg, Mapping) and isinstance(cfg.get("rsi"), Mapping):
                eff_rsi = RSIConfig.from_mapping(cfg.get("rsi"))
            if eff_rsi is not None and eff_rsi.worktrees_parent_dir:
                wt_cand = Path(eff_rsi.worktrees_parent_dir)
                eff_rsi_wt = (
                    wt_cand.resolve(strict=False)
                    if wt_cand.is_absolute()
                    else (eff_project_root / wt_cand).resolve(strict=False)
                )
            else:
                eff_rsi_wt = (eff_project_root.parent / ".rsi_worktrees").resolve(strict=False)

        raw_projects = cfg.get("projects", {}) if isinstance(cfg, Mapping) else {}
        if not isinstance(raw_projects, Mapping):
            raw_projects = {}

        raw_roots = raw_projects.get("roots", {})
        roots: dict[str, Path] = {}
        rejected_roots: dict[str, str] = {}
        if isinstance(raw_roots, Mapping):
            for raw_alias, raw_val in raw_roots.items():
                alias = str(raw_alias).strip().lower()
                if not alias:
                    continue
                resolved, reason = validate_project_root(
                    alias,
                    raw_val,
                    project_root=eff_project_root,
                    rsi_worktrees_root=eff_rsi_wt,
                )
                if resolved is not None:
                    roots[alias] = resolved
                else:
                    rejected_roots[alias] = reason or "Invalid project root."

        raw_transport = str(raw_projects.get("transport", "stream") or "stream").strip().lower()
        transport: Literal["stream", "acp"] = "acp" if raw_transport == "acp" else "stream"

        raw_mode = str(raw_projects.get("default_mode", "accept-edits") or "accept-edits").strip().lower()
        if raw_mode == "plan":
            default_mode: Literal["plan", "accept-edits", "auto"] = "plan"
        elif raw_mode == "auto":
            default_mode = "auto"
        else:
            default_mode = "accept-edits"

        raw_policy = raw_projects.get("policy")
        policy = ProjectPolicyConfig.from_mapping(raw_policy if isinstance(raw_policy, Mapping) else None)

        return cls(
            enabled=bool(raw_projects.get("enabled", True)),
            transport=transport,
            roots=MappingProxyType(roots),
            rejected_roots=MappingProxyType(rejected_roots),
            default_root=str(raw_projects.get("default_root", "") or "").strip().lower(),
            default_mode=default_mode,
            allow_auto_mode=bool(raw_projects.get("allow_auto_mode", False)),
            max_concurrent_runs=_parse_pos_int(raw_projects.get("max_concurrent_runs"), 1, minimum=1),
            max_project_runs_per_day=_parse_cap_int(raw_projects.get("max_project_runs_per_day"), -1),
            exclusive_with_rsi=bool(raw_projects.get("exclusive_with_rsi", True)),
            turn_timeout_s=_parse_min_float(raw_projects.get("turn_timeout_s"), 1800.0, minimum=5.0),
            agy_binary=str(raw_projects.get("agy_binary", "") or "").strip(),
            agy_model=str(raw_projects.get("agy_model", "") or "").strip(),
            min_agy_version=_parse_version_tuple(raw_projects.get("min_agy_version")),
            bootstrap_readme=bool(raw_projects.get("bootstrap_readme", True)),
            bootstrap_gitignore=bool(raw_projects.get("bootstrap_gitignore", True)),
            bootstrap_git_init=bool(raw_projects.get("bootstrap_git_init", True)),
            capture_agy_log=bool(raw_projects.get("capture_agy_log", True)),
            enable_native_fallback=bool(raw_projects.get("enable_native_fallback", True)),
            auto_verify=bool(raw_projects.get("auto_verify", True)),
            max_worktrees_per_project=_parse_pos_int(raw_projects.get("max_worktrees_per_project"), 5, minimum=1),
            policy=policy,
        )
