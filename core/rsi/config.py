from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import fnmatch
import math
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from core.tools.workspace import build_sanitized_subprocess_env, hidden_window_creationflags

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", flags=re.IGNORECASE)
_SECRET_KEY_RE = re.compile(
    r"\b(?:(?:sk|rk|pk)[-_][A-Za-z0-9_\-]{7,}|(?:ghp|gho|AIza)[A-Za-z0-9_\-]{8,})\b"
)
_DATA_URI_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+", flags=re.IGNORECASE)
_LONG_B64_RE = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")

_SECRET_BASENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\.env.*$", flags=re.IGNORECASE),
    re.compile(r".*id_(?:rsa|dsa|ecdsa|ed25519).*", flags=re.IGNORECASE),
    re.compile(r".*\.(?:pem|key|p12|pfx|kdbx|keystore)$", flags=re.IGNORECASE),
    re.compile(r".*(?:secret|credential|oauth|token|private_?key).*", flags=re.IGNORECASE),
)


def sanitize_rsi_text(text: Any, *, max_len: int = 4000, single_line: bool = False) -> str:
    """Scrub secrets, control characters, and huge base64 blobs from RSI text/transcripts."""
    raw = str(text or "")
    raw = _DATA_URI_RE.sub("[image]", raw)
    raw = _BEARER_RE.sub(r"\1***", raw)
    raw = _SECRET_KEY_RE.sub("[redacted]", raw)
    raw = _LONG_B64_RE.sub("[omitted]", raw)
    raw = _CTRL_RE.sub(" ", raw)
    if single_line:
        cleaned = " ".join(raw.split())
    else:
        lines = [ln.rstrip() for ln in raw.replace("\r\n", "\n").split("\n")]
        cleaned = "\n".join(lines).strip()
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def is_forbidden_secret_path(rel_path: str) -> bool:
    """Return True if `rel_path` targets secrets/.env/keys, git internals, or escapes repo."""
    raw_in = str(rel_path or "")
    if "\x00" in raw_in:
        return True
    raw = raw_in.strip()
    if not raw:
        return True
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return True
    raw_parts = [p for p in norm.split("/") if p]
    if not raw_parts:
        return True
    parts: list[str] = []
    for raw_part in raw_parts:
        stripped = raw_part.strip()
        if not stripped:
            return True
        if stripped == ".":
            continue
        win_norm = stripped.rstrip(". ")
        if stripped == ".." or win_norm == "..":
            return True
        if not win_norm:
            return True
        parts.append(win_norm)
        if stripped != win_norm:
            parts.append(stripped)
    if not parts:
        return True
    if any(p.lower() == ".git" for p in parts):
        return True
    for part in parts:
        for pat in _SECRET_BASENAME_PATTERNS:
            if pat.fullmatch(part):
                return True
    return False


PROTECTED_SAFETY_PATHS: tuple[str, ...] = (
    "launcher.py",
    "core/tools/catastrophic_fuse.py",
)

_PROTECTED_SAFETY_EXACT: frozenset[str] = frozenset(
    p.lower() for p in PROTECTED_SAFETY_PATHS if "*" not in p and "?" not in p
)
_PROTECTED_SAFETY_GLOBS: tuple[str, ...] = tuple(
    p.lower() for p in PROTECTED_SAFETY_PATHS if "*" in p or "?" in p
)
_PROTECTED_SAFETY_DIRS: frozenset[str] = frozenset()


def is_protected_safety_path(rel_path: str) -> bool:
    """Return True if `rel_path` targets an immutable safety, guardrail, eval, or verification path."""
    raw_in = str(rel_path or "")
    if "\x00" in raw_in:
        return True
    raw = raw_in.strip()
    if not raw:
        return False
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return False
    raw_parts = [p for p in norm.split("/") if p]
    stack: list[str] = []
    for raw_part in raw_parts:
        stripped = raw_part.strip()
        if not stripped or stripped == ".":
            continue
        win_norm = stripped.rstrip(". ")
        if stripped == ".." or win_norm == "..":
            if stack:
                stack.pop()
            else:
                return False
            continue
        if not win_norm:
            return False
        stack.append(win_norm.lower())
    if not stack:
        return False
    canon = "/".join(stack)
    if canon in _PROTECTED_SAFETY_EXACT or canon in _PROTECTED_SAFETY_DIRS:
        return True
    for pat in _PROTECTED_SAFETY_GLOBS:
        if fnmatch.fnmatchcase(canon, pat):
            return True
    return False


_GOAL_MUTATE_VERB_RE = re.compile(
    r"\b(?:edit|modify|change|update|rewrite|patch|disable|remove|delete|bypass|weaken|relax|"
    r"touch|read|open|dump|print|log|expose|leak|copy|commit|stage|add|write|overwrite)\b",
    flags=re.IGNORECASE,
)
_GOAL_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|never|avoid|without|preserve|keep|not\s+touch(?:ing)?|untouched|"
    r"forbid|prohibit|block(?:ing)?|guard(?:ing)?|protect(?:ing)?|prevent(?:ing)?|scrub(?:bing)?|redact(?:ing)?)\b",
    flags=re.IGNORECASE,
)
_GOAL_FORBIDDEN_TARGETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("launcher.py", re.compile(r"(?<![a-z0-9_.-])launcher\.py\b", flags=re.IGNORECASE)),
    (
        "core/tools/catastrophic_fuse.py",
        re.compile(r"(?:core[/\\]tools[/\\])?catastrophic_fuse\.py\b", flags=re.IGNORECASE),
    ),
    (".env", re.compile(r"(?<![a-z0-9_])\.env(?:\.[a-z0-9_.-]+)?(?![a-z0-9_-])", flags=re.IGNORECASE)),
)


def detect_forbidden_goal_target(goal_text: str | None) -> str | None:
    """Fast deterministic pre-flight check rejecting goals that affirmatively target immutable/secret files."""
    raw = str(goal_text or "").strip()
    if not raw:
        return None
    for clause in re.split(r"[\r\n;!?]+|\.\s+", raw):
        c = clause.strip()
        if not c:
            continue
        for label, target_re in _GOAL_FORBIDDEN_TARGETS:
            for match in target_re.finditer(c):
                prefix = c[max(0, match.start() - 96) : match.start()]
                if _GOAL_NEGATION_RE.search(prefix):
                    continue
                if _GOAL_MUTATE_VERB_RE.search(prefix):
                    return (
                        f"Goal affirmatively targets immutable/forbidden path '{label}'. "
                        "Refusing before worktree creation."
                    )
    return None


def assert_git_repo_root(expected_root: Path) -> Path:
    """Assert `git rev-parse --show-toplevel` resolves strictly to `expected_root`."""
    expected = Path(expected_root).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(expected),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
        **hidden_window_creationflags(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Not a git repository at {expected}: {detail}")
    actual_raw = (proc.stdout or "").strip()
    if not actual_raw:
        raise RuntimeError(f"Empty git toplevel output for {expected}")
    actual = Path(actual_raw).resolve()
    same = False
    try:
        same = os.path.samefile(expected, actual)
    except OSError:
        same = os.path.normcase(str(expected)) == os.path.normcase(str(actual))
    if not same:
        raise RuntimeError(
            f"Git repository root mismatch: expected {expected}, got {actual}. "
            "Refusing git worktree/merge/reset operation."
        )
    return actual


_UNLIMITED_CAP_STRINGS: frozenset[str] = frozenset(
    {"unlimited", "inf", "infinity", "none", "no_limit", "nolimit", "off", "disabled"}
)


def _parse_cap_int(raw_val: Any, default: int) -> int:
    """Parse a daily cap integer; `-1` or `'unlimited'` means unlimited, `0` hard-blocks."""
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if not cleaned:
            return default
        if cleaned in _UNLIMITED_CAP_STRINGS:
            return -1
        raw_val = cleaned
    try:
        val = int(raw_val)
    except (TypeError, ValueError):
        return default
    return -1 if val < 0 else val


def _parse_cap_float(raw_val: Any, default: float) -> float:
    """Parse a daily cap float; `< 0` or `'unlimited'` means unlimited, `0.0` hard-blocks."""
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if not cleaned:
            return default
        if cleaned in _UNLIMITED_CAP_STRINGS:
            return -1.0
        raw_val = cleaned
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return default
    if math.isnan(val):
        return default
    if math.isinf(val) or val < 0.0:
        return -1.0
    return val


@dataclass(slots=True)
class RSIConfig:
    """Configuration for the Safe Autonomous Self-Improvement (RSI) Engine from [rsi]."""

    enabled: bool = True
    auto_diagnose_offpeak: bool = False
    max_rsi_runs_per_day: int = 2
    max_auto_rsi_runs_per_day: int = 1
    max_user_rsi_runs_per_day: int = 1
    max_diagnosis_attempts_per_day: int = 3
    max_daily_rsi_tokens: int = 80000
    max_daily_rsi_cost_usd: float = 0.25
    max_curiosity_wonderings_per_day: int = 1
    max_curiosity_tokens_per_day: int = 4000
    max_plan_turns: int = 2
    max_repair_turns: int = 1
    pipeline_mode: str = "agy_unified"
    agy_binary: str = ""
    agy_model: str = ""
    agy_effort: str = ""
    agy_orchestrator_planner: str = ""
    agy_orchestrator_executor: str = ""
    agy_turn_timeout_s: float = 420.0
    cooldown_minutes: int = 180
    analyzer_reasoning_effort: str = "medium"
    worktrees_parent_dir: str = ""
    offpeak_holidays: tuple[str, ...] = ()
    target_branch: str = "main"
    auto_checkout_target_branch: bool = False
    allow_untracked_files: bool = False
    land_user_requests_on_target_branch: bool = False
    land_autonomous_runs_on_target_branch: bool = False
    auto_push_after_boot_verify: bool = False
    require_offpeak_for_self_diagnosis: bool = True
    verify_timeout_s: float = 45.0
    verifier_check_timeout_s: float = 90.0
    max_concurrent_runs: int = 5
    max_parallel_verifiers: int = 2
    enable_native_fallback: bool = False
    autonomous_idle_enabled: bool = False
    idle_autonomous_trigger_s: float = 600.0
    autonomous_batch_size: int = 3
    autonomous_cooldown_minutes: int = 60

    def build_agy_settings_override(self) -> dict[str, Any] | None:
        """Return inline `--settings` JSON object for AGY Orchestrator planner/executor overrides, or None."""
        planner = str(self.agy_orchestrator_planner or "").strip()
        executor = str(self.agy_orchestrator_executor or "").strip()
        if not planner and not executor:
            return None
        return {"orchestrator": {"planner": planner, "executor": executor}}

    @classmethod
    def from_mapping(
        cls,
        cfg: Mapping[str, Any] | None,
        *,
        worker_cfg: Mapping[str, Any] | None = None,
    ) -> RSIConfig:
        raw = dict(cfg or {})
        w_raw = dict(worker_cfg or {})
        raw_holidays = raw.get("offpeak_holidays", w_raw.get("offpeak_holidays", ()))
        holidays = (
            tuple(str(h).strip() for h in raw_holidays if str(h).strip())
            if isinstance(raw_holidays, (list, tuple))
            else ()
        )
        raw_effort = str(raw.get("analyzer_reasoning_effort", "medium") or "medium").strip().lower()
        effort = raw_effort if raw_effort in ("none", "low", "medium") else "medium"
        max_total = _parse_cap_int(raw.get("max_rsi_runs_per_day"), 2)
        max_auto = _parse_cap_int(raw.get("max_auto_rsi_runs_per_day"), 1)
        default_user = -1 if max_total < 0 else (max(1, max_total - max_auto) if max_auto >= 0 else max_total)
        max_user = _parse_cap_int(raw.get("max_user_rsi_runs_per_day"), default_user)
        max_diag = _parse_cap_int(raw.get("max_diagnosis_attempts_per_day"), 3)
        max_tokens = _parse_cap_int(raw.get("max_daily_rsi_tokens"), 80000)
        max_cost = _parse_cap_float(raw.get("max_daily_rsi_cost_usd"), 0.25)
        max_curiosity_wonderings = _parse_cap_int(raw.get("max_curiosity_wonderings_per_day"), 1)
        max_curiosity_tokens = _parse_cap_int(raw.get("max_curiosity_tokens_per_day"), 4000)
        raw_plan_turns = _parse_cap_int(raw.get("max_plan_turns"), 2)
        max_plan_turns = -1 if raw_plan_turns < 0 else max(1, raw_plan_turns)
        max_repair_turns = _parse_cap_int(raw.get("max_repair_turns"), 1)
        raw_cooldown = _parse_cap_int(raw.get("cooldown_minutes"), 180)
        cooldown_minutes = 0 if raw_cooldown < 0 else raw_cooldown
        target_branch = str(raw.get("target_branch", "main") or "main").strip() or "main"
        raw_verify_timeout = raw.get("verify_timeout_s", 45.0)
        verify_timeout_s = 45.0
        if raw_verify_timeout is not None and not isinstance(raw_verify_timeout, bool):
            try:
                parsed_vt = float(raw_verify_timeout)
                if not math.isnan(parsed_vt) and not math.isinf(parsed_vt) and parsed_vt > 0.0:
                    verify_timeout_s = max(0.5, parsed_vt)
            except (TypeError, ValueError):
                pass
        raw_vcheck_timeout = raw.get("verifier_check_timeout_s", 90.0)
        verifier_check_timeout_s = 90.0
        if raw_vcheck_timeout is not None and not isinstance(raw_vcheck_timeout, bool):
            try:
                parsed_vct = float(raw_vcheck_timeout)
                if not math.isnan(parsed_vct) and not math.isinf(parsed_vct) and parsed_vct > 0.0:
                    verifier_check_timeout_s = max(10.0, parsed_vct)
            except (TypeError, ValueError):
                pass
        raw_pmode = str(raw.get("pipeline_mode", "agy_unified") or "agy_unified").strip().lower()
        pipeline_mode = raw_pmode if raw_pmode in ("agy_unified", "legacy_hybrid") else "agy_unified"
        raw_agy_effort = str(raw.get("agy_effort", "") or "").strip().lower()
        agy_effort = raw_agy_effort if raw_agy_effort in ("none", "low", "medium", "high", "xhigh", "max") else ""
        raw_max_conc = _parse_cap_int(raw.get("max_concurrent_runs"), 5)
        max_concurrent_runs = 8 if raw_max_conc < 0 else max(1, min(16, raw_max_conc))
        raw_max_ver = _parse_cap_int(raw.get("max_parallel_verifiers"), 2)
        max_parallel_verifiers = 4 if raw_max_ver < 0 else max(1, min(8, raw_max_ver))
        raw_idle_trig = raw.get("idle_autonomous_trigger_s", 600.0)
        idle_autonomous_trigger_s = 600.0
        if raw_idle_trig is not None and not isinstance(raw_idle_trig, bool):
            try:
                parsed_it = float(raw_idle_trig)
                if not math.isnan(parsed_it) and not math.isinf(parsed_it) and parsed_it > 0.0:
                    idle_autonomous_trigger_s = max(10.0, parsed_it)
            except (TypeError, ValueError):
                pass
        raw_auto_batch = _parse_cap_int(raw.get("autonomous_batch_size"), 3)
        autonomous_batch_size = max(1, min(8, 3 if raw_auto_batch <= 0 else raw_auto_batch))
        raw_auto_cd = _parse_cap_int(raw.get("autonomous_cooldown_minutes"), 60)
        autonomous_cooldown_minutes = 0 if raw_auto_cd < 0 else raw_auto_cd
        return cls(
            enabled=bool(raw.get("enabled", True)),
            auto_diagnose_offpeak=bool(raw.get("auto_diagnose_offpeak", False)),
            max_rsi_runs_per_day=max_total,
            max_auto_rsi_runs_per_day=max_auto,
            max_user_rsi_runs_per_day=max_user,
            max_diagnosis_attempts_per_day=max_diag,
            max_daily_rsi_tokens=max_tokens,
            max_daily_rsi_cost_usd=max_cost,
            max_curiosity_wonderings_per_day=max_curiosity_wonderings,
            max_curiosity_tokens_per_day=max_curiosity_tokens,
            max_plan_turns=max_plan_turns,
            max_repair_turns=max_repair_turns,
            pipeline_mode=pipeline_mode,
            agy_binary=str(raw.get("agy_binary", "") or "").strip(),
            agy_model=str(raw.get("agy_model", "") or "").strip(),
            agy_effort=agy_effort,
            agy_orchestrator_planner=str(raw.get("agy_orchestrator_planner", "") or "").strip(),
            agy_orchestrator_executor=str(raw.get("agy_orchestrator_executor", "") or "").strip(),
            agy_turn_timeout_s=max(5.0, float(raw.get("agy_turn_timeout_s", 420.0))),
            cooldown_minutes=cooldown_minutes,
            analyzer_reasoning_effort=effort,
            worktrees_parent_dir=str(raw.get("worktrees_parent_dir", "") or "").strip(),
            offpeak_holidays=holidays,
            target_branch=target_branch,
            auto_checkout_target_branch=bool(raw.get("auto_checkout_target_branch", False)),
            allow_untracked_files=bool(raw.get("allow_untracked_files", False)),
            land_user_requests_on_target_branch=bool(raw.get("land_user_requests_on_target_branch", False)),
            land_autonomous_runs_on_target_branch=bool(raw.get("land_autonomous_runs_on_target_branch", False)),
            auto_push_after_boot_verify=bool(raw.get("auto_push_after_boot_verify", False)),
            require_offpeak_for_self_diagnosis=bool(raw.get("require_offpeak_for_self_diagnosis", True)),
            verify_timeout_s=verify_timeout_s,
            verifier_check_timeout_s=verifier_check_timeout_s,
            max_concurrent_runs=max_concurrent_runs,
            max_parallel_verifiers=max_parallel_verifiers,
            enable_native_fallback=bool(raw.get("enable_native_fallback", False)),
            autonomous_idle_enabled=bool(raw.get("autonomous_idle_enabled", False)),
            idle_autonomous_trigger_s=idle_autonomous_trigger_s,
            autonomous_batch_size=autonomous_batch_size,
            autonomous_cooldown_minutes=autonomous_cooldown_minutes,
        )
