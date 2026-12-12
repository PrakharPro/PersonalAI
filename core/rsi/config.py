from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from typing import Any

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


@dataclass(slots=True)
class RSIConfig:
    """Configuration for the Safe Autonomous Self-Improvement (RSI) Engine from [rsi]."""

    enabled: bool = True
    auto_diagnose_offpeak: bool = False
    max_rsi_runs_per_day: int = 2
    max_auto_rsi_runs_per_day: int = 1
    max_user_rsi_runs_per_day: int = 1
    max_plan_turns: int = 2
    max_repair_turns: int = 1
    agy_binary: str = ""
    agy_model: str = ""
    agy_turn_timeout_s: float = 420.0
    cooldown_minutes: int = 180
    analyzer_reasoning_effort: str = "medium"
    worktrees_parent_dir: str = ""
    offpeak_holidays: tuple[str, ...] = ()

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
        max_total = max(0, int(raw.get("max_rsi_runs_per_day", 2)))
        max_auto = max(0, int(raw.get("max_auto_rsi_runs_per_day", 1)))
        max_user = max(0, int(raw.get("max_user_rsi_runs_per_day", max(1, max_total - max_auto))))
        return cls(
            enabled=bool(raw.get("enabled", True)),
            auto_diagnose_offpeak=bool(raw.get("auto_diagnose_offpeak", False)),
            max_rsi_runs_per_day=max_total,
            max_auto_rsi_runs_per_day=max_auto,
            max_user_rsi_runs_per_day=max_user,
            max_plan_turns=max(1, int(raw.get("max_plan_turns", 2))),
            max_repair_turns=max(0, int(raw.get("max_repair_turns", 1))),
            agy_binary=str(raw.get("agy_binary", "") or "").strip(),
            agy_model=str(raw.get("agy_model", "") or "").strip(),
            agy_turn_timeout_s=max(5.0, float(raw.get("agy_turn_timeout_s", 420.0))),
            cooldown_minutes=max(0, int(raw.get("cooldown_minutes", 180))),
            analyzer_reasoning_effort=effort,
            worktrees_parent_dir=str(raw.get("worktrees_parent_dir", "") or "").strip(),
            offpeak_holidays=holidays,
        )
