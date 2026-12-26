from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
import hashlib
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Final

from core.bus import Event, Priority
from core.loader import PluginContext, sense
from core.tools.workspace import hidden_window_creationflags

_BLOCKED_NAMES: Final[frozenset[str]] = frozenset({"credentials.json", "secrets.json", "id_rsa", "id_ed25519"})
_BLOCKED_SUFFIXES: Final[tuple[str, ...]] = (".pem", ".key", ".pfx", ".p12", ".secret", ".secrets")
_REVERT_SUBJECT_RE: Final[re.Pattern[str]] = re.compile(r"(?i)(?:^revert\b|\b(?:revert|rollback|backout|undo)\b)")
_MAX_HISTORY: Final[int] = 32
_MAX_HOT_FILES: Final[int] = 5


def is_blocked_secret_path(path: Path | str) -> bool:
    """Return True for .env* and credential/key paths that must never be inspected or leaked."""
    parts = [p.lower() for p in str(path or "").replace("\\", "/").strip().split("/") if p]
    if not parts:
        return False
    return any(p.startswith(".env") for p in parts) or parts[-1] in _BLOCKED_NAMES or parts[-1].endswith(_BLOCKED_SUFFIXES)


def _run_git_readonly(workspace: Path, args: Sequence[str], *, timeout_s: float) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, float(timeout_s)),
            check=False,
            **hidden_window_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return False, ""
    return (True, proc.stdout or "") if proc.returncode == 0 else (False, "")


def _parse_porcelain_path(line: str) -> str:
    if len(line) < 4:
        return ""
    raw = line[3:].strip()
    if " -> " in raw:
        raw = raw.split(" -> ", 1)[1].strip()
    return raw.strip('"').replace("\\", "/").strip()


def _parse_numstat_line(line: str) -> tuple[str, int] | None:
    parts = line.split("\t")
    if len(parts) < 3:
        return None
    raw_path = parts[2].strip()
    if " => " in raw_path:
        raw_path = raw_path.split(" => ", 1)[1].strip("}")
    path = raw_path.replace("\\", "/").strip()
    if not path:
        return None
    added = int(parts[0]) if parts[0].strip().isdigit() else 0
    deleted = int(parts[1]) if parts[1].strip().isdigit() else 0
    return path, added + deleted


def _empty_snapshot(workspace: Path | str) -> dict[str, Any]:
    return {
        "ok": False, "is_git_repo": False, "workspace": str(workspace),
        "dirty_files": [], "file_churn": {}, "total_churn": 0,
        "commit_touch_counts": {}, "revert_commit_count": 0, "revert_subjects": [],
        "skipped_secret_files": 0, "signature": "", "read_only": True, "mutating": False,
    }


def collect_git_snapshot(workspace: Path | str, *, recent_commits: int = 8, timeout_s: float = 2.5) -> dict[str, Any]:
    """Collect a read-only git status/numstat/revert snapshot without reading file contents."""
    ws = Path(workspace)
    if not ws.is_dir():
        return _empty_snapshot(workspace)
    ok_top, top_out = _run_git_readonly(ws, ["rev-parse", "--show-toplevel"], timeout_s=timeout_s)
    if not ok_top or not top_out.strip():
        return _empty_snapshot(workspace)
    toplevel = Path(top_out.strip()).resolve(strict=False)
    ws_resolved = ws.resolve(strict=False)
    if toplevel == Path.home().resolve(strict=False) and ws_resolved != toplevel:
        return _empty_snapshot(workspace)

    skipped: set[str] = set()
    dirty_files: list[str] = []
    dirty_seen: set[str] = set()
    file_churn: dict[str, int] = {}

    ok_st, st_out = _run_git_readonly(ws, ["status", "--porcelain=v1", "-uall"], timeout_s=timeout_s)
    if ok_st:
        for line in st_out.splitlines():
            path = _parse_porcelain_path(line)
            if not path:
                continue
            if is_blocked_secret_path(path):
                skipped.add(path.lower())
            elif path not in dirty_seen:
                dirty_seen.add(path)
                dirty_files.append(path)

    for diff_args in (["diff", "--numstat"], ["diff", "--cached", "--numstat"]):
        ok_diff, diff_out = _run_git_readonly(ws, diff_args, timeout_s=timeout_s)
        if not ok_diff:
            continue
        for line in diff_out.splitlines():
            parsed = _parse_numstat_line(line)
            if parsed is None:
                continue
            path, churn = parsed
            if is_blocked_secret_path(path):
                skipped.add(path.lower())
                continue
            file_churn[path] = file_churn.get(path, 0) + churn
            if path not in dirty_seen:
                dirty_seen.add(path)
                dirty_files.append(path)

    commit_touches: dict[str, int] = {}
    revert_subjects: list[str] = []
    revert_count = 0
    limit = max(1, min(50, int(recent_commits)))
    ok_log, log_out = _run_git_readonly(
        ws, ["log", "-n", str(limit), "--format=__COMMIT__%x1f%H%x1f%ct%x1f%s", "--numstat"], timeout_s=timeout_s
    )
    if ok_log:
        for line in log_out.splitlines():
            if not line.strip():
                continue
            if line.startswith("__COMMIT__\x1f"):
                fields = line.split("\x1f", 3)
                subj = fields[3].strip() if len(fields) >= 4 else ""
                if subj and _REVERT_SUBJECT_RE.search(subj):
                    revert_count += 1
                    if len(revert_subjects) < 5:
                        revert_subjects.append("[redacted]" if is_blocked_secret_path(subj) else subj[:120])
                continue
            parsed = _parse_numstat_line(line)
            if parsed is None:
                continue
            path, _ = parsed
            if is_blocked_secret_path(path):
                skipped.add(path.lower())
            else:
                commit_touches[path] = commit_touches.get(path, 0) + 1

    dirty_files.sort()
    sig_src = "|".join(f"{p}:{file_churn.get(p, 0)}" for p in dirty_files)
    signature = hashlib.sha256(sig_src.encode("utf-8", errors="replace")).hexdigest()[:16] if sig_src else ""
    return {
        "ok": True, "is_git_repo": True, "workspace": str(ws),
        "dirty_files": dirty_files, "file_churn": file_churn, "total_churn": sum(file_churn.values()),
        "commit_touch_counts": commit_touches, "revert_commit_count": revert_count,
        "revert_subjects": revert_subjects, "skipped_secret_files": len(skipped),
        "signature": signature, "read_only": True, "mutating": False,
    }


def _count_oscillation_reverts(snapshots: Sequence[tuple[float, dict[str, Any]]]) -> int:
    osc, seen, prev = 0, set(), ""
    for _ts, snap in snapshots:
        sig = str(snap.get("signature") or "")
        if not sig:
            prev = ""
            continue
        if prev and sig != prev and sig in seen:
            osc += 1
        seen.add(sig)
        prev = sig
    return osc


def _ws_key(workspace: Path | str) -> str:
    return str(Path(workspace).resolve(strict=False)).lower()


@sense("git_velocity", description="Read-only git edit-thrash, revert-loop, and test-failure velocity sense")
class GitVelocitySense:
    """Tracks read-only git churn, hot-file revisit streaks, revert loops, and failure velocity."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._ctx: PluginContext | None = None
        self._default_window_s = 300.0
        self._default_threshold = 0.45
        self._snapshots: dict[str, deque[tuple[float, dict[str, Any]]]] = {}
        self._failures: dict[str, deque[dict[str, Any]]] = {}

    async def start(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        cfg = ctx.config or {}
        if "window_s" in cfg:
            self._default_window_s = max(10.0, float(cfg["window_s"]))
        if "threshold" in cfg:
            self._default_threshold = min(1.0, max(0.1, float(cfg["threshold"])))

    async def stop(self) -> None:
        self._ctx = None

    def record_failure(
        self, workspace: Path | str, *, source: str = "test", signature: str = "", file_path: str = "", now: float | None = None
    ) -> int:
        ts = float(self._clock() if now is None else now)
        safe_path = "" if is_blocked_secret_path(file_path) else str(file_path or "").replace("\\", "/").strip()
        bucket = self._failures.setdefault(_ws_key(workspace), deque(maxlen=_MAX_HISTORY))
        bucket.append({"ts": ts, "source": str(source or "test"), "signature": str(signature or "")[:120], "file_path": safe_path})
        return len(bucket)

    def assess_workspace_velocity(
        self,
        workspace: Path | str,
        *,
        failure_events: Sequence[Mapping[str, Any]] | None = None,
        now: float | None = None,
        window_s: float | None = None,
        recent_commits: int = 8,
        threshold: float | None = None,
        snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_window = max(10.0, float(self._default_window_s if window_s is None else window_s))
        eff_thresh = min(1.0, max(0.1, float(self._default_threshold if threshold is None else threshold)))
        ts_now = float(self._clock() if now is None else now)
        cutoff = ts_now - eff_window
        snap = dict(snapshot) if snapshot is not None else collect_git_snapshot(workspace, recent_commits=recent_commits)
        if not snap.get("ok") or not snap.get("is_git_repo"):
            return {
                "ok": False, "workspace": str(workspace), "thrashing": False, "thrash_score": 0.0,
                "severity": "none", "edit_churn": 0, "max_revisit_streak": 0, "revert_indicators": 0,
                "failure_streak": 0, "hot_files": [], "dirty_files": [], "reasons": [],
                "skipped_secret_files": int(snap.get("skipped_secret_files") or 0), "read_only": True, "mutating": False,
            }

        key = _ws_key(workspace)
        snaps = self._snapshots.setdefault(key, deque(maxlen=_MAX_HISTORY))
        while snaps and snaps[0][0] < cutoff:
            snaps.popleft()
        snaps.append((ts_now, snap))
        fails = self._failures.setdefault(key, deque(maxlen=_MAX_HISTORY))
        while fails and float(fails[0].get("ts", 0.0)) < cutoff:
            fails.popleft()

        revisit_counts: dict[str, int] = {}
        latest_churn = {str(p): int(v) for p, v in (snap.get("file_churn") or {}).items() if not is_blocked_secret_path(str(p))}
        commit_touches = {str(p): int(v) for p, v in (snap.get("commit_touch_counts") or {}).items() if not is_blocked_secret_path(str(p))}
        delta_churn, prev_total = 0, None
        for _ts, item in snaps:
            touched = {str(p) for p in (item.get("dirty_files") or ()) if p and not is_blocked_secret_path(str(p))}
            touched |= {str(p) for p, val in (item.get("file_churn") or {}).items() if p and int(val or 0) > 0 and not is_blocked_secret_path(str(p))}
            for ps in touched:
                revisit_counts[ps] = revisit_counts.get(ps, 0) + 1
            cur_total = int(item.get("total_churn") or 0)
            if prev_total is not None and cur_total > prev_total:
                delta_churn += cur_total - prev_total
            prev_total = cur_total

        hot_rows = sorted(
            (
                {"path": p, "revisits": revisit_counts.get(p, 0) + commit_touches.get(p, 0), "churn": latest_churn.get(p, 0), "commit_touches": commit_touches.get(p, 0)}
                for p in (set(revisit_counts) | set(latest_churn) | set(commit_touches))
                if (revisit_counts.get(p, 0) + commit_touches.get(p, 0)) > 0 or latest_churn.get(p, 0) > 0
            ),
            key=lambda r: (r["revisits"], r["churn"], r["commit_touches"], r["path"]),
            reverse=True,
        )
        hot_files = hot_rows[:_MAX_HOT_FILES]
        max_revisit = int(hot_files[0]["revisits"]) if hot_files else 0
        edit_churn = int(snap.get("total_churn") or 0) + delta_churn
        revert_indicators = int(snap.get("revert_commit_count") or 0) + _count_oscillation_reverts(snaps)
        extra_fails = sum(
            1 for ev in (failure_events or ())
            if isinstance(ev, Mapping) and not (isinstance(ev.get("ts"), (int, float)) and float(ev["ts"]) < cutoff)
        )
        failure_streak = len(fails) + extra_fails

        raw_score = (
            min(1.0, edit_churn / 120.0) * 0.25 + min(1.0, max(0, max_revisit - 1) / 4.0) * 0.30
            + min(1.0, revert_indicators / 2.0) * 0.25 + min(1.0, failure_streak / 4.0) * 0.20
            + (0.10 if (max_revisit >= 2 and failure_streak >= 2) else 0.0)
        )
        thrash_score = round(min(1.0, max(0.0, raw_score)), 3)
        thrashing = bool(thrash_score >= eff_thresh or revert_indicators >= 2 or (failure_streak >= 3 and max_revisit >= 2))
        reasons = [
            *([] if not (hot_files and max_revisit >= 2) else [f"hot_file_revisits:{hot_files[0]['path']}({max_revisit})"]),
            *([] if revert_indicators <= 0 else [f"revert_loop:{revert_indicators}"]),
            *([] if failure_streak <= 0 else [f"failure_streak:{failure_streak}"]),
            *([] if edit_churn < 40 else [f"high_churn:{edit_churn}"]),
        ]
        result: dict[str, Any] = {
            "ok": True, "workspace": str(snap.get("workspace") or workspace), "thrashing": thrashing,
            "thrash_score": thrash_score, "severity": "high" if thrash_score >= 0.70 else ("elevated" if thrashing else "none"),
            "edit_churn": edit_churn, "max_revisit_streak": max_revisit, "revert_indicators": revert_indicators,
            "failure_streak": failure_streak, "hot_files": hot_files,
            "dirty_files": [str(p) for p in (snap.get("dirty_files") or ()) if not is_blocked_secret_path(str(p))],
            "reasons": reasons, "skipped_secret_files": int(snap.get("skipped_secret_files") or 0),
            "read_only": True, "mutating": False,
        }
        if self._ctx is not None and thrashing:
            self._ctx.bus.emit_nowait(Event(topic="sense.git.velocity_thrash", payload=result, source="git_velocity", priority=Priority.NORMAL))
        return result


_DEFAULT_SENSE = GitVelocitySense()


def assess_workspace_velocity(
    workspace: Path | str,
    *,
    failure_events: Sequence[Mapping[str, Any]] | None = None,
    now: float | None = None,
    window_s: float = 300.0,
    recent_commits: int = 8,
    threshold: float = 0.45,
    sense_instance: GitVelocitySense | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assess read-only git churn, hot-file revisit streaks, revert loops, and failure velocity."""
    return (sense_instance or _DEFAULT_SENSE).assess_workspace_velocity(
        workspace, failure_events=failure_events, now=now, window_s=window_s,
        recent_commits=recent_commits, threshold=threshold, snapshot=snapshot,
    )
