from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import py_compile
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Final
import uuid

from core.bus import Event, Priority
from core.tools.registry import ToolContext, ToolRegistry, ToolResult, ToolSpec, ToolTier
from core.tools.workspace import hidden_window_creationflags

logger = logging.getLogger("desktop_friend.steward")

STEWARD_LIGHTNING_MODEL: Final[str] = "nvidia/nemotron-3.5-lightning-30b-a3b"
STEWARD_DEEP_MODEL: Final[str] = "nvidia/nemotron-3.5-super-vl-120b-a12b"

SENSITIVE_PRIVACY_MARKERS: Final[tuple[str, ...]] = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "protonpass",
    ".env",
    "password",
    "credential",
    "secret",
    "inprivate",
    "incognito",
    "bank",
    "checkout",
    "stripe",
    "paypal",
    "login",
    "signin",
    "oauth",
    "2fa",
    "authenticator",
)

PROTECTED_PROCESS_NAMES: Final[frozenset[str]] = frozenset(
    {
        "explorer.exe",
        "dwm.exe",
        "csrss.exe",
        "lsass.exe",
        "svchost.exe",
        "system",
        "registry",
        "smss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "code.exe",
        "antigravity.exe",
        "windowsterminal.exe",
        "wt.exe",
        "powershell.exe",
        "pwsh.exe",
    }
)

ORPHAN_ALLOWLIST_MARKERS: Final[tuple[str, ...]] = (
    "pytest",
    "playwright",
    "--headless",
    "chromedriver",
    "msedgedriver",
    "vitest",
    "jest",
)

TEMP_CLUTTER_EXTS: Final[frozenset[str]] = frozenset(
    {
        ".tmp",
        ".crdownload",
        ".part",
        ".err",
        ".dmp",
    }
)

INDEXABLE_DOC_EXTS: Final[frozenset[str]] = frozenset(
    {
        ".pdf",
        ".md",
        ".txt",
        ".py",
        ".json",
        ".csv",
        ".docx",
    }
)

_DUP_COPY_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<base>.+?)(?:\s*\(\d+\)|\s*-\s*Copy)(?P<ext>\.[^.\\/]+)?$",
    re.IGNORECASE,
)

MAX_PROPOSALS: Final[int] = 60
MAX_LEDGER_ITEMS: Final[int] = 120
MAX_INDEXABLE_BYTES: Final[int] = 15 * 1024 * 1024
DEFAULT_THRESHOLD: Final[float] = 0.55
MIN_THRESHOLD: Final[float] = 0.20
MAX_THRESHOLD: Final[float] = 0.95
MIN_REGIME_DEBOUNCE_S: Final[float] = 12.0


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path, *, max_bytes: int = 64 * 1024 * 1024) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _is_late_night(dt: datetime) -> bool:
    return 1 <= dt.hour < 5


def check_privacy_blackout(
    *,
    window_title: str = "",
    process_name: str = "",
    active_url: str = "",
    fullscreen_active: bool = False,
    privacy_mode: bool = False,
) -> tuple[bool, str]:
    """Deterministic blackout gate blocking subconscious LLM/vision access during sensitive contexts."""
    if privacy_mode:
        return True, "privacy_mode"
    if fullscreen_active:
        return True, "fullscreen_active"
    blob = " ".join(
        part for part in (str(window_title or ""), str(process_name or ""), str(active_url or "")) if part
    ).lower()
    if not blob:
        return False, ""
    for marker in SENSITIVE_PRIVACY_MARKERS:
        if marker in blob:
            return True, marker
    return False, ""


def classify_regime(process_name: str = "", window_title: str = "") -> str:
    proc = str(process_name or "").strip().lower()
    title = str(window_title or "").strip().lower()
    if any(tok in proc for tok in ("godot", "blender", "unity", "unreal")):
        return "gamedev_3d"
    if any(tok in proc for tok in ("windowsterminal", "wt.exe", "powershell", "pwsh", "cmd.exe", "bash")):
        return "terminal"
    if any(tok in proc for tok in ("code.exe", "cursor.exe", "pycharm", "devenv", "antigravity", "idea64", "webstorm")):
        return "coding"
    if any(tok in proc for tok in ("chrome", "msedge", "firefox", "brave", "arc.exe", "obsidian", "acrobat", "sumatra")):
        if any(tok in title for tok in ("arxiv", "docs", "documentation", "github", "stackoverflow", "pdf", "spec")):
            return "research"
        return "research"
    return "other"


def default_process_scanner() -> list[dict[str, Any]]:
    """Inspect live OS processes on Windows without flashing a console window."""
    if sys.platform != "win32":
        return []
    ps_script = (
        "$now = Get-Date; "
        "Get-CimInstance Win32_Process | ForEach-Object { "
        "$age = 0; if ($_.CreationDate) { $age = [int]($now - $_.CreationDate).TotalSeconds }; "
        "$gp = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; "
        "$hasWin = $false; if ($gp -and $gp.MainWindowHandle -ne 0) { $hasWin = $true }; "
        "[pscustomobject]@{ "
        "pid = [int]$_.ProcessId; "
        "ppid = [int]$_.ParentProcessId; "
        "name = [string]$_.Name; "
        "rss_mb = [math]::Round(([double]$_.WorkingSetSize / 1MB), 1); "
        "cmdline = [string]$_.CommandLine; "
        "has_window = $hasWin; "
        "age_s = $age "
        "} } | ConvertTo-Json -Compress -Depth 2"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            check=False,
            **hidden_window_creationflags(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
        if isinstance(raw, Mapping):
            raw = [raw]
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            out.append(
                {
                    "pid": int(item.get("pid") or 0),
                    "ppid": int(item.get("ppid") or 0),
                    "name": str(item.get("name") or ""),
                    "rss_mb": float(item.get("rss_mb") or 0.0),
                    "cmdline": str(item.get("cmdline") or ""),
                    "has_window": bool(item.get("has_window", False)),
                    "age_s": float(item.get("age_s") or 0.0),
                }
            )
        return out
    except Exception:
        logger.debug("Steward process scan failed", exc_info=True)
        return []


def default_process_killer(pid: int, expected_name: str) -> tuple[bool, str]:
    """Terminate a process only after re-verifying PID+name match and non-protected status."""
    target_pid = int(pid or 0)
    exp_name = str(expected_name or "").strip().lower()
    if target_pid <= 4 or not exp_name:
        return False, "invalid_target"
    if target_pid in (os.getpid(), os.getppid()):
        return False, "protected_self_process"
    if exp_name in PROTECTED_PROCESS_NAMES:
        return False, f"protected_process:{exp_name}"
    if sys.platform == "win32":
        verify_cmd = f"(Get-Process -Id {target_pid} -ErrorAction SilentlyContinue).ProcessName"
        try:
            vp = subprocess.run(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", verify_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                check=False,
                **hidden_window_creationflags(),
            )
            live_stem = vp.stdout.strip().lower()
            exp_stem = exp_name[:-4] if exp_name.endswith(".exe") else exp_name
            if not live_stem:
                return False, "pid_not_found"
            if live_stem != exp_stem and f"{live_stem}.exe" != exp_name:
                return False, f"pid_name_mismatch:{live_stem}"
            kp = subprocess.run(
                ["taskkill", "/PID", str(target_pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                check=False,
                **hidden_window_creationflags(),
            )
            if kp.returncode == 0:
                return True, f"terminated:{target_pid}"
            return False, (kp.stderr or kp.stdout or f"taskkill_rc_{kp.returncode}").strip()[:180]
        except Exception as exc:
            return False, str(exc)[:180]
    try:
        os.kill(target_pid, signal.SIGTERM)
        return True, f"sigterm:{target_pid}"
    except Exception as exc:
        return False, str(exc)[:180]


def _default_stats(date_str: str) -> dict[str, Any]:
    return {
        "subconscious_calls_today": 0,
        "subconscious_date": date_str,
        "checkpoints_created": 0,
        "docs_indexed": 0,
        "files_quarantined": 0,
        "bytes_reclaimed": 0,
        "processes_reaped": 0,
        "ghost_shifts_run": 0,
        "proposals_approved": 0,
        "proposals_dismissed": 0,
        "actions_undone": 0,
        "privacy_blackouts": 0,
        "foreground_yields": 0,
    }


def _git_status_dirty(ws_path: Path) -> tuple[bool, list[str], str, str]:
    """Return (is_git_repo, dirty_rel_paths, porcelain_raw, diff_stat)."""
    if not ws_path.is_dir():
        return False, [], "", ""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(ws_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
            **hidden_window_creationflags(),
        )
        if top.returncode != 0 or not top.stdout.strip():
            return False, [], "", ""
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(ws_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            check=False,
            **hidden_window_creationflags(),
        )
        if proc.returncode != 0:
            return True, [], "", ""
        porcelain = proc.stdout or ""
        dirty: list[str] = []
        for raw_ln in porcelain.splitlines():
            if len(raw_ln) < 4:
                continue
            rel = raw_ln[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            if rel.startswith('"') and rel.endswith('"') and len(rel) >= 2:
                rel = rel[1:-1]
            if rel and not rel.startswith(".kiri_shadow"):
                dirty.append(rel)
        diff_stat = ""
        if dirty:
            ds = subprocess.run(
                ["git", "diff", "--stat"],
                cwd=str(ws_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.5,
                check=False,
                **hidden_window_creationflags(),
            )
            if ds.returncode == 0:
                diff_stat = (ds.stdout or "").strip()[:1200]
        return True, dirty, porcelain, diff_stat
    except Exception:
        return False, [], "", ""


class StewardEngine:
    """Unprompted System & Human Stewardship daemon powered by the isolated NVIDIA Key-2 subconscious lane."""

    def __init__(
        self,
        *,
        state_path: Path | str = Path("data/steward_state.json"),
        quarantine_dir: Path | str = Path("data/steward_quarantine"),
        downloads_dir: Path | str | None = None,
        bus: Any = None,
        state: Any = None,
        brain: Any = None,
        memory_store: Any = None,
        recall_engine: Any = None,
        experience_engine: Any = None,
        checkpoint_manager: Any = None,
        indexer: Any = None,
        foresight_engine: Any = None,
        compute_governor: Any = None,
        enabled: bool = True,
        cadence_s: float = 300.0,
        max_rpm: int = 12,
        daily_call_cap: int = 240,
        auto_quarantine_temp: bool = False,
        auto_reap_orphans: bool = False,
        ghost_shift_enabled: bool = True,
        dirty_checkpoint_idle_s: float = 900.0,
        handover_min_idle_s: float = 1800.0,
        stale_temp_age_hours: float = 48.0,
        clock: Callable[[], float] = time.monotonic,
        now_dt_provider: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        process_scanner: Callable[[], list[dict[str, Any]]] | None = None,
        process_killer: Callable[[int, str], tuple[bool, str]] | None = None,
    ) -> None:
        self._state_path = Path(state_path)
        self._quarantine_dir = Path(quarantine_dir)
        self._downloads_dir = Path(downloads_dir) if downloads_dir is not None else (Path.home() / "Downloads")
        self._bus = bus
        self._state = state
        self._brain = brain
        self._memory_store = memory_store
        self._recall_engine = recall_engine
        self._experience_engine = experience_engine
        self._checkpoint_manager = checkpoint_manager
        self._indexer = indexer
        self._foresight_engine = foresight_engine
        self._compute_governor = compute_governor

        self._clock = clock
        self._now_dt_provider = now_dt_provider
        self._process_scanner = process_scanner or default_process_scanner
        self._process_killer = process_killer or default_process_killer

        self._config: dict[str, Any] = {
            "enabled": bool(enabled),
            "cadence_s": max(30.0, float(cadence_s)),
            "max_rpm": max(1, int(max_rpm)),
            "daily_call_cap": max(1, int(daily_call_cap)),
            "auto_quarantine_temp": bool(auto_quarantine_temp),
            "auto_reap_orphans": bool(auto_reap_orphans),
            "ghost_shift_enabled": bool(ghost_shift_enabled),
            "dirty_checkpoint_idle_s": max(60.0, float(dirty_checkpoint_idle_s)),
            "handover_min_idle_s": max(60.0, float(handover_min_idle_s)),
            "stale_temp_age_hours": max(24.0, float(stale_temp_age_hours)),
        }
        today = self._today_str()
        self._thresholds: dict[str, float] = {}
        self._proposals: list[dict[str, Any]] = []
        self._ledger: list[dict[str, Any]] = []
        self._handover: dict[str, Any] | None = None
        self._stats: dict[str, Any] = _default_stats(today)
        self._dirty_fingerprints: dict[str, str] = {}
        self._indexed_downloads: dict[str, float] = {}
        self._current_regime: str = "other"

        self._rpm_window: deque[float] = deque()
        self._error_events: deque[tuple[float, str]] = deque()
        self._last_regime_change_mono: float = 0.0
        self._last_idle_ghost_mono: float = 0.0
        self._last_window_title: str = ""
        self._last_process_name: str = ""
        self._last_url: str = ""
        self._running_sweep = False
        self._lock = threading.RLock()
        self._unsubs: list[Callable[[], None]] = []
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

        self._load()

    def _today_str(self) -> str:
        return self._now_dt_provider().astimezone(timezone.utc).strftime("%Y-%m-%d")

    def _now_iso(self) -> str:
        return self._now_dt_provider().astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _roll_daily_stats_locked(self) -> None:
        today = self._today_str()
        if str(self._stats.get("subconscious_date") or "") != today:
            self._stats["subconscious_date"] = today
            self._stats["subconscious_calls_today"] = 0

    def _load(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return
            if isinstance(raw.get("config"), Mapping):
                for k, v in raw["config"].items():
                    if k in self._config:
                        self._config[k] = v
                self._config["cadence_s"] = max(30.0, float(self._config["cadence_s"]))
                self._config["max_rpm"] = max(1, int(self._config["max_rpm"]))
                self._config["daily_call_cap"] = max(1, int(self._config["daily_call_cap"]))
                self._config["stale_temp_age_hours"] = max(24.0, float(self._config["stale_temp_age_hours"]))
            if isinstance(raw.get("thresholds"), Mapping):
                self._thresholds = {
                    str(k): max(MIN_THRESHOLD, min(MAX_THRESHOLD, float(v)))
                    for k, v in raw["thresholds"].items()
                }
            if isinstance(raw.get("proposals"), list):
                self._proposals = [dict(p) for p in raw["proposals"] if isinstance(p, Mapping)][-MAX_PROPOSALS:]
            if isinstance(raw.get("ledger"), list):
                self._ledger = [dict(a) for a in raw["ledger"] if isinstance(a, Mapping)][-MAX_LEDGER_ITEMS:]
            if isinstance(raw.get("handover"), Mapping):
                self._handover = dict(raw["handover"])
            if isinstance(raw.get("stats"), Mapping):
                base = _default_stats(self._today_str())
                for k in base:
                    if k in raw["stats"]:
                        base[k] = raw["stats"][k]
                self._stats = base
            if isinstance(raw.get("dirty_fingerprints"), Mapping):
                self._dirty_fingerprints = {str(k): str(v) for k, v in raw["dirty_fingerprints"].items()}
            if isinstance(raw.get("indexed_downloads"), Mapping):
                self._indexed_downloads = {str(k): float(v) for k, v in raw["indexed_downloads"].items()}
            if raw.get("current_regime"):
                self._current_regime = str(raw["current_regime"])
            self._roll_daily_stats_locked()
        except Exception:
            logger.warning("Failed loading Steward state from %s", self._state_path, exc_info=True)

    def _persist(self) -> None:
        with self._lock:
            self._roll_daily_stats_locked()
            payload = {
                "config": dict(self._config),
                "thresholds": dict(self._thresholds),
                "proposals": self._proposals[-MAX_PROPOSALS:],
                "ledger": self._ledger[-MAX_LEDGER_ITEMS:],
                "handover": dict(self._handover) if isinstance(self._handover, Mapping) else None,
                "stats": dict(self._stats),
                "dirty_fingerprints": dict(self._dirty_fingerprints),
                "indexed_downloads": dict(self._indexed_downloads),
                "current_regime": self._current_regime,
            }
        try:
            _write_json_atomic(self._state_path, payload)
        except Exception:
            logger.debug("Failed persisting Steward state", exc_info=True)

    def _emit(self, topic: str, payload: dict[str, Any], priority: Priority = Priority.NORMAL) -> None:
        if self._bus is None:
            return
        ev = Event(topic=topic, payload=payload, source="steward", priority=priority)
        if hasattr(self._bus, "emit_nowait"):
            try:
                self._bus.emit_nowait(ev)
                return
            except Exception:
                pass
        if hasattr(self._bus, "publish"):
            try:
                asyncio.get_running_loop().create_task(self._bus.publish(ev))
            except Exception:
                pass

    def _resolve(self, direct: Any, *state_attrs: str) -> Any:
        if direct is not None:
            return direct
        if self._state is not None:
            for attr in state_attrs:
                cand = getattr(self._state, attr, None)
                if cand is not None:
                    return cand
        return None

    def _default_workspace_path(self, explicit: str | Path | None = None) -> Path:
        raw = str(
            explicit
            or (getattr(self._state, "active_workspace_path", "") if self._state is not None else "")
            or ""
        ).strip()
        if raw:
            return Path(raw).resolve(strict=False)
        return Path.cwd().resolve(strict=False)

    def _record_ledger(
        self,
        *,
        ring: int,
        kind: str,
        title: str,
        summary: str,
        undoable: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = {
            "id": f"act_{uuid.uuid4().hex[:8]}",
            "ts": self._now_iso(),
            "ring": int(ring),
            "kind": str(kind),
            "title": str(title)[:140],
            "summary": str(summary)[:320],
            "undoable": bool(undoable),
            "undone": False,
            "metadata": dict(metadata or {}),
        }
        with self._lock:
            self._ledger.append(item)
            self._ledger = self._ledger[-MAX_LEDGER_ITEMS:]
        self._persist()
        self._emit("steward.action.handled", item)
        return item

    def _stage_proposal(
        self,
        *,
        kind: str,
        dedupe_key: str,
        title: str,
        summary: str,
        payload: Mapping[str, Any] | None = None,
        verified_value: float = 0.72,
        flow_depth: float = 0.25,
    ) -> tuple[dict[str, Any], bool]:
        """Stage a deduplicated Ring-1 proposal and return (proposal, created_new)."""
        with self._lock:
            for existing in self._proposals:
                if existing.get("status") == "pending" and existing.get("dedupe_key") == dedupe_key:
                    existing["summary"] = str(summary)[:360]
                    existing["payload"] = dict(payload or {})
                    existing["updated_at"] = self._now_iso()
                    self._persist()
                    return dict(existing), False
        gate = self.evaluate_interruption(kind, verified_value=verified_value, flow_depth=flow_depth)
        prop = {
            "id": f"prop_{uuid.uuid4().hex[:8]}",
            "ts": self._now_iso(),
            "updated_at": self._now_iso(),
            "kind": str(kind),
            "dedupe_key": str(dedupe_key),
            "status": "pending",
            "title": str(title)[:140],
            "summary": str(summary)[:360],
            "evi": gate["evi"],
            "threshold": gate["threshold"],
            "notify": gate["notify"],
            "payload": dict(payload or {}),
        }
        with self._lock:
            self._proposals.append(prop)
            self._proposals = self._proposals[-MAX_PROPOSALS:]
        self._persist()
        self._emit("steward.proposal.created", prop)
        return prop, True

    # ------------------------------------------------------------------
    # Lifecycle & EventBus wiring
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._bus is not None and hasattr(self._bus, "subscribe") and not self._unsubs:
            self._unsubs = [
                self._bus.subscribe("sense.system.high_load", self._handle_high_load_event, priority=Priority.LOW, name="steward.high_load"),
                self._bus.subscribe("sense.idle.threshold", self._handle_idle_threshold_event, priority=Priority.LOW, name="steward.idle"),
                self._bus.subscribe("sense.idle.resumed", self._handle_idle_resumed_event, priority=Priority.LOW, name="steward.resumed"),
                self._bus.subscribe("sense.window.changed", self._handle_window_changed_event, priority=Priority.LOW, name="steward.window"),
                self._bus.subscribe("tool.error", self._handle_error_event, priority=Priority.LOW, name="steward.tool_err"),
                self._bus.subscribe("chat.turn.error", self._handle_error_event, priority=Priority.LOW, name="steward.chat_err"),
            ]
        self._stop_event.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._daemon_loop(), name="steward:subconscious_daemon")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:
                pass
        self._unsubs.clear()
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self._task = None

    async def _daemon_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cadence = max(30.0, float(self._config.get("cadence_s", 300.0)))
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=cadence)
                except TimeoutError:
                    pass
                if self._stop_event.is_set():
                    break
                if bool(self._config.get("enabled", True)):
                    await self.run_sweep(kind="all")
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("Steward daemon tick error", exc_info=True)

    async def _handle_high_load_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        await self.inspect_system_pressure(ev.payload if isinstance(ev.payload, Mapping) else None)

    async def _handle_idle_threshold_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        p = ev.payload if isinstance(ev.payload, Mapping) else {}
        idle_s = float(p.get("idle_s") or p.get("seconds") or p.get("threshold_s") or 0.0)
        await self.run_dirty_repo_insurance(idle_s=idle_s)
        if bool(self._config.get("ghost_shift_enabled", True)) and idle_s >= float(
            self._config.get("dirty_checkpoint_idle_s", 900.0)
        ):
            now_m = self._clock()
            if (now_m - self._last_idle_ghost_mono) >= 1800.0:
                self._last_idle_ghost_mono = now_m
                await self.run_ghost_shift(trigger="idle")

    async def _handle_idle_resumed_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        p = ev.payload if isinstance(ev.payload, Mapping) else {}
        idle_s = float(p.get("idle_s") or p.get("idle_duration_s") or p.get("duration_s") or 0.0)
        await self.on_user_resumed(idle_s)

    def _handle_window_changed_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        self.on_window_changed(ev.payload if isinstance(ev.payload, Mapping) else {})

    async def _handle_error_event(self, ev: Event) -> None:
        if not bool(self._config.get("enabled", True)):
            return
        await self.on_struggle_signal(ev.payload if isinstance(ev.payload, Mapping) else {})

    # ------------------------------------------------------------------
    # Anti-Clippy Interruption Economics
    # ------------------------------------------------------------------

    def evaluate_interruption(
        self,
        kind: str,
        *,
        verified_value: float,
        flow_depth: float = 0.3,
    ) -> dict[str, Any]:
        k = str(kind or "generic").strip()
        with self._lock:
            tau = float(self._thresholds.get(k, DEFAULT_THRESHOLD))
        evi = round(float(verified_value) - 0.55 * float(flow_depth), 4)
        return {
            "notify": evi > tau,
            "evi": evi,
            "threshold": round(tau, 4),
            "kind": k,
        }

    def record_proposal_feedback(self, proposal_id: str, *, accepted: bool) -> dict[str, Any]:
        with self._lock:
            target = next((p for p in self._proposals if p.get("id") == proposal_id), None)
            if target is None:
                return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
            kind = str(target.get("kind") or "generic")
            cur_tau = float(self._thresholds.get(kind, DEFAULT_THRESHOLD))
            if accepted:
                next_tau = max(0.25, round(cur_tau - 0.05, 4))
            else:
                next_tau = min(MAX_THRESHOLD, round(cur_tau + 0.10, 4))
            self._thresholds[kind] = next_tau
        self._persist()
        return {"ok": True, "kind": kind, "threshold": next_tau, "previous": cur_tau}

    # ------------------------------------------------------------------
    # Isolated NVIDIA Key-2 Subconscious LLM Lane
    # ------------------------------------------------------------------

    def _current_privacy_context(self) -> tuple[bool, str]:
        st = self._state
        title = str(self._last_window_title or (getattr(st, "active_window_title", "") if st is not None else "") or "")
        proc = str(self._last_process_name or (getattr(st, "active_process", "") if st is not None else "") or "")
        url = str(self._last_url or (getattr(st, "active_url", "") if st is not None else "") or "")
        fullscreen = bool(getattr(st, "fullscreen_active", False)) if st is not None else False
        privacy_mode = bool(getattr(st, "privacy_mode", False)) if st is not None else False
        return check_privacy_blackout(
            window_title=title,
            process_name=proc,
            active_url=url,
            fullscreen_active=fullscreen,
            privacy_mode=privacy_mode,
        )

    async def _call_subconscious_llm(
        self,
        prompt: str,
        *,
        deep: bool = False,
        max_tokens: int = 320,
    ) -> dict[str, Any]:
        blocked, reason = self._current_privacy_context()
        if blocked:
            with self._lock:
                self._stats["privacy_blackouts"] = int(self._stats.get("privacy_blackouts", 0)) + 1
            self._persist()
            return {"ok": False, "skipped": True, "reason": f"privacy_blackout:{reason}"}

        brain = self._resolve(self._brain, "brain")
        if brain is None or not hasattr(brain, "respond"):
            return {"ok": False, "skipped": True, "reason": "no_brain"}

        gov = self._resolve(self._compute_governor, "compute_governor")
        if gov is not None and str(getattr(gov, "mode", "") or "").lower() == "survival_offline":
            return {"ok": False, "skipped": True, "reason": "survival_offline"}

        now_m = self._clock()
        with self._lock:
            self._roll_daily_stats_locked()
            if int(self._stats.get("subconscious_calls_today", 0)) >= int(self._config.get("daily_call_cap", 240)):
                return {"ok": False, "skipped": True, "reason": "daily_call_cap_reached"}
            while self._rpm_window and (now_m - self._rpm_window[0]) >= 60.0:
                self._rpm_window.popleft()
            if len(self._rpm_window) >= int(self._config.get("max_rpm", 12)):
                return {"ok": False, "skipped": True, "reason": "rpm_limit_reached"}

        nv_key_count = 0
        if hasattr(brain, "_resolve_provider_api_keys"):
            try:
                nv_key_count = len(brain._resolve_provider_api_keys("nvidia"))
            except Exception:
                nv_key_count = 0
        if bool(getattr(brain, "is_foreground_busy", False)) and nv_key_count < 2:
            with self._lock:
                self._stats["foreground_yields"] = int(self._stats.get("foreground_yields", 0)) + 1
            self._persist()
            return {"ok": False, "skipped": True, "reason": "foreground_busy_single_key"}

        primary_prov = str(getattr(getattr(brain, "config", None), "primary_provider", "") or "").strip().lower()
        model_ov = None
        if primary_prov == "nvidia":
            model_ov = None if deep else STEWARD_LIGHTNING_MODEL

        from core.brain import BrainContext

        ctx = BrainContext(
            surface="bubble",
            key_lane="steward",
            isolate_from_kiri_persona=True,
            model_override=model_ov,
            effort_override="high" if deep else "none",
        )
        with self._lock:
            self._rpm_window.append(now_m)
            self._stats["subconscious_calls_today"] = int(self._stats.get("subconscious_calls_today", 0)) + 1
        self._persist()
        try:
            resp = await brain.respond(
                prompt,
                context=ctx,
                mode="tutor" if deep else "banter",
                max_tokens_override=max_tokens,
                include_history=False,
            )
            return {
                "ok": True,
                "text": str(getattr(resp, "bubble", "") or "").strip(),
                "provider": str(getattr(resp, "provider", "") or ""),
                "model": str(getattr(resp, "model", "") or ""),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}

    # ------------------------------------------------------------------
    # Ring-0 / Ring-1 Autonomous Stewardship Behaviors
    # ------------------------------------------------------------------

    async def run_dirty_repo_insurance(
        self,
        workspace_path: str | Path | None = None,
        *,
        force: bool = False,
        idle_s: float = 0.0,
    ) -> dict[str, Any]:
        ws = self._default_workspace_path(workspace_path)
        cp_mgr = self._resolve(self._checkpoint_manager, "checkpoint_manager")
        if cp_mgr is None or not hasattr(cp_mgr, "create_checkpoint"):
            return {"ok": True, "skipped": True, "reason": "no_checkpoint_manager"}

        is_git, dirty_files, porcelain, _diff_stat = await asyncio.to_thread(_git_status_dirty, ws)
        if not is_git or not dirty_files:
            return {"ok": True, "skipped": True, "reason": "clean_or_not_git"}

        now_dt = self._now_dt_provider()
        idle_gate = float(self._config.get("dirty_checkpoint_idle_s", 900.0))
        if not force and idle_s < idle_gate and not _is_late_night(now_dt):
            return {"ok": True, "skipped": True, "reason": "below_idle_threshold"}

        fp = hashlib.sha256(porcelain.encode("utf-8", errors="replace")).hexdigest()[:24]
        ws_key = str(ws)
        with self._lock:
            if not force and self._dirty_fingerprints.get(ws_key) == fp:
                return {"ok": True, "skipped": True, "reason": "unchanged_dirty_fingerprint"}

        existing_files = [f for f in dirty_files if (ws / f).is_file()]
        if not existing_files:
            return {"ok": True, "skipped": True, "reason": "no_existing_dirty_files"}

        label = f"Steward crash-insurance ({len(existing_files)} dirty file(s))"
        res = await asyncio.to_thread(
            cp_mgr.create_checkpoint,
            ws,
            label,
            files=existing_files,
            source="steward",
        )
        if not isinstance(res, Mapping) or not res.get("ok"):
            return {"ok": False, "error": str((res or {}).get("error") or "checkpoint_failed")}

        with self._lock:
            self._dirty_fingerprints[ws_key] = fp
            self._stats["checkpoints_created"] = int(self._stats.get("checkpoints_created", 0)) + 1
        cp_info = res.get("checkpoint") if isinstance(res.get("checkpoint"), Mapping) else res
        cp_id = str(cp_info.get("id") or cp_info.get("checkpoint_id") or "")
        entry = self._record_ledger(
            ring=0,
            kind="dirty_repo_checkpoint",
            title=f"Checkpointed {len(existing_files)} uncommitted file(s)",
            summary=f"Saved crash-insurance snapshot `{cp_id}` in {ws.name} without touching git HEAD or index.",
            undoable=False,
            metadata={"workspace": ws_key, "checkpoint_id": cp_id, "files": existing_files[:20]},
        )
        return {"ok": True, "checkpoint_id": cp_id, "files": existing_files, "ledger_entry": entry}

    def _quarantine_files(self, file_paths: Sequence[Path], *, reason: str) -> dict[str, Any]:
        batch_id = f"q_{uuid.uuid4().hex[:8]}"
        batch_dir = self._quarantine_dir / batch_id
        moved: list[dict[str, Any]] = []
        total_bytes = 0
        for src in file_paths:
            if not src.is_file() or src.is_symlink():
                continue
            try:
                sz = int(src.stat().st_size)
                batch_dir.mkdir(parents=True, exist_ok=True)
                dest_name = f"{len(moved):03d}_{src.name}"
                dest = batch_dir / dest_name
                shutil.move(str(src), str(dest))
                moved.append(
                    {
                        "original_path": str(src),
                        "quarantined_path": str(dest),
                        "name": src.name,
                        "size_bytes": sz,
                    }
                )
                total_bytes += sz
            except Exception as exc:
                logger.debug("Failed quarantining %s: %s", src, exc)
        if not moved:
            return {"ok": False, "error": "no_files_moved"}
        manifest = {
            "batch_id": batch_id,
            "created_at": self._now_iso(),
            "reason": reason,
            "items": moved,
            "total_bytes": total_bytes,
            "undone": False,
        }
        _write_json_atomic(batch_dir / "manifest.json", manifest)
        with self._lock:
            self._stats["files_quarantined"] = int(self._stats.get("files_quarantined", 0)) + len(moved)
            self._stats["bytes_reclaimed"] = int(self._stats.get("bytes_reclaimed", 0)) + total_bytes
        mb = round(total_bytes / (1024 * 1024), 2)
        entry = self._record_ledger(
            ring=0,
            kind="quarantine_files",
            title=f"Quarantined {len(moved)} clutter file(s) ({mb} MB)",
            summary=f"Moved {len(moved)} file(s) to reversible quarantine batch `{batch_id}` ({reason}).",
            undoable=True,
            metadata={"batch_id": batch_id, "manifest_path": str(batch_dir / "manifest.json"), "count": len(moved), "bytes": total_bytes},
        )
        return {"ok": True, "batch_id": batch_id, "moved": moved, "total_bytes": total_bytes, "ledger_entry": entry}

    async def scan_downloads_and_temp(
        self,
        downloads_dir: Path | str | None = None,
        *,
        auto_index: bool = True,
    ) -> dict[str, Any]:
        target_dir = Path(downloads_dir) if downloads_dir is not None else self._downloads_dir
        if not target_dir.is_dir():
            return {"ok": True, "skipped": True, "reason": "downloads_dir_missing"}

        now_ts = self._now_dt_provider().timestamp()
        min_age_s = max(24.0, float(self._config.get("stale_temp_age_hours", 48.0))) * 3600.0
        indexer = self._resolve(self._indexer, "indexer", "knowledge_indexer")

        indexed_now: list[str] = []
        clutter_candidates: list[dict[str, Any]] = []

        direct_files = sorted(
            (p for p in target_dir.iterdir() if p.is_file() and not p.is_symlink()),
            key=lambda p: p.name.lower(),
        )
        for fp in direct_files:
            try:
                st = fp.stat()
            except OSError:
                continue
            ext = fp.suffix.lower()
            age_s = max(0.0, now_ts - float(st.st_mtime))

            # Auto-index fresh readable documents (non-temp)
            if auto_index and ext in INDEXABLE_DOC_EXTS and st.st_size <= MAX_INDEXABLE_BYTES:
                fp_key = str(fp)
                prev_mtime = self._indexed_downloads.get(fp_key)
                if prev_mtime is None or float(st.st_mtime) > float(prev_mtime):
                    did_index = False
                    if indexer is not None and hasattr(indexer, "index_file"):
                        try:
                            res_idx = indexer.index_file(str(fp))
                            if inspect.isawaitable(res_idx):
                                await res_idx
                            did_index = True
                        except Exception:
                            logger.debug("Steward failed auto-indexing %s", fp, exc_info=True)
                    else:
                        did_index = True
                    if did_index:
                        with self._lock:
                            self._indexed_downloads[fp_key] = float(st.st_mtime)
                            self._stats["docs_indexed"] = int(self._stats.get("docs_indexed", 0)) + 1
                        indexed_now.append(fp.name)

            # Never quarantine files newer than min_age_s
            if age_s < min_age_s:
                continue

            if ext in TEMP_CLUTTER_EXTS or fp.name.lower().endswith(".log.old"):
                clutter_candidates.append(
                    {"path": str(fp), "name": fp.name, "size_bytes": int(st.st_size), "reason": "stale_temp"}
                )
                continue

            m = _DUP_COPY_RE.match(fp.name)
            if m:
                canon_name = f"{m.group('base').rstrip()}{m.group('ext') or ''}"
                canon_path = target_dir / canon_name
                if canon_path.is_file() and canon_path != fp:
                    dup_hash = await asyncio.to_thread(_sha256_file, fp)
                    canon_hash = await asyncio.to_thread(_sha256_file, canon_path)
                    if dup_hash and canon_hash and dup_hash == canon_hash:
                        clutter_candidates.append(
                            {
                                "path": str(fp),
                                "name": fp.name,
                                "size_bytes": int(st.st_size),
                                "reason": f"exact_duplicate_of:{canon_name}",
                            }
                        )

        if indexed_now:
            self._record_ledger(
                ring=0,
                kind="downloads_indexed",
                title=f"Auto-indexed {len(indexed_now)} file(s) from {target_dir.name}",
                summary=", ".join(indexed_now[:6]) + ("..." if len(indexed_now) > 6 else ""),
                undoable=False,
                metadata={"dir": str(target_dir), "files": indexed_now[:20]},
            )
        else:
            self._persist()

        quarantined: dict[str, Any] | None = None
        proposal: dict[str, Any] | None = None
        if clutter_candidates:
            total_mb = round(sum(int(c["size_bytes"]) for c in clutter_candidates) / (1024 * 1024), 2)
            if bool(self._config.get("auto_quarantine_temp", False)):
                quarantined = await asyncio.to_thread(
                    self._quarantine_files,
                    [Path(c["path"]) for c in clutter_candidates],
                    reason=f"auto_sweep:{target_dir.name}",
                )
            else:
                dedupe_sig = hashlib.sha256(
                    "|".join(sorted(c["path"] for c in clutter_candidates)).encode("utf-8")
                ).hexdigest()[:12]
                names = ", ".join(c["name"] for c in clutter_candidates[:5])
                proposal, _ = self._stage_proposal(
                    kind="quarantine_clutter",
                    dedupe_key=f"clutter:{target_dir}:{dedupe_sig}",
                    title=f"Quarantine {len(clutter_candidates)} stale file(s) ({total_mb} MB)",
                    summary=f"Found stale temp files & exact duplicates in {target_dir.name}: {names}. Reversible with 1-click Undo.",
                    payload={"files": clutter_candidates, "downloads_dir": str(target_dir)},
                    verified_value=0.75,
                    flow_depth=0.25,
                )

        return {
            "ok": True,
            "indexed": indexed_now,
            "clutter_count": len(clutter_candidates),
            "clutter": clutter_candidates,
            "quarantined": quarantined,
            "proposal": proposal,
        }

    async def inspect_system_pressure(self, vitals: Mapping[str, Any] | None = None) -> dict[str, Any]:
        procs = await asyncio.to_thread(self._process_scanner)
        if not procs:
            return {"ok": True, "orphans": [], "hogs": [], "reaped": []}

        ram_pct = float((vitals or {}).get("ram_percent") or 0.0)
        if ram_pct <= 0.0 and self._state is not None and hasattr(self._state, "get_fact"):
            try:
                ram_pct = float(self._state.get_fact("vitals.ram_percent") or 0.0)
            except Exception:
                ram_pct = 0.0

        live_pids = {int(p.get("pid") or 0) for p in procs}
        self_pids = {os.getpid(), os.getppid()}
        orphans: list[dict[str, Any]] = []
        hogs: list[dict[str, Any]] = []
        reaped: list[dict[str, Any]] = []
        proposals: list[dict[str, Any]] = []

        for proc in procs:
            pid = int(proc.get("pid") or 0)
            ppid = int(proc.get("ppid") or 0)
            name = str(proc.get("name") or "")
            name_low = name.lower()
            cmd_low = str(proc.get("cmdline") or "").lower()
            rss_mb = float(proc.get("rss_mb") or 0.0)
            has_win = bool(proc.get("has_window", False))
            age_s = float(proc.get("age_s") or 0.0)

            if pid <= 4 or pid in self_pids or name_low in PROTECTED_PROCESS_NAMES:
                continue

            is_orphan_marker = any(m in name_low or m in cmd_low for m in ORPHAN_ALLOWLIST_MARKERS)
            is_dead_parent_orphan = (
                ppid > 4
                and ppid not in live_pids
                and (not has_win)
                and age_s >= 1800.0
                and is_orphan_marker
            )
            if is_dead_parent_orphan:
                orphans.append(proc)
                if bool(self._config.get("auto_reap_orphans", False)):
                    ok_kill, detail = await asyncio.to_thread(self._process_killer, pid, name)
                    reaped.append({"pid": pid, "name": name, "ok": ok_kill, "detail": detail})
                    if ok_kill:
                        with self._lock:
                            self._stats["processes_reaped"] = int(self._stats.get("processes_reaped", 0)) + 1
                        self._record_ledger(
                            ring=0,
                            kind="reap_orphan",
                            title=f"Reaped orphan worker {name} (PID {pid})",
                            summary=f"Terminated dead-parent headless worker freeing ~{rss_mb:.0f} MB RAM ({detail}).",
                            undoable=False,
                            metadata={"pid": pid, "name": name, "rss_mb": rss_mb},
                        )
                else:
                    prop, _ = self._stage_proposal(
                        kind="reap_process",
                        dedupe_key=f"reap:{pid}:{name_low}",
                        title=f"Reap orphan {name} (PID {pid}, {rss_mb:.0f} MB)",
                        summary=f"Headless worker with dead parent (PPID {ppid}) running for {int(age_s // 60)}m.",
                        payload={"pid": pid, "name": name, "rss_mb": rss_mb, "reason": "dead_parent_orphan"},
                        verified_value=0.82,
                        flow_depth=0.20,
                    )
                    proposals.append(prop)
                continue

            # Foreground / heavy memory hogs: NEVER auto-kill! Always stage Ring-1 proposal.
            if ram_pct >= 85.0 and rss_mb >= 2048.0:
                hogs.append(proc)
                prop, _ = self._stage_proposal(
                    kind="reap_process",
                    dedupe_key=f"reap:{pid}:{name_low}",
                    title=f"Reclaim {rss_mb / 1024:.1f} GB from {name} (PID {pid})",
                    summary=f"RAM is at {ram_pct:.0f}%. Confirm if you want to terminate {name} (PID {pid}).",
                    payload={"pid": pid, "name": name, "rss_mb": rss_mb, "reason": "high_ram_hog"},
                    verified_value=0.86,
                    flow_depth=0.35,
                )
                proposals.append(prop)

        return {"ok": True, "orphans": orphans, "hogs": hogs, "reaped": reaped, "proposals": proposals}

    async def run_ghost_shift(
        self,
        workspace_path: str | Path | None = None,
        *,
        trigger: str = "idle",
        force: bool = False,
    ) -> dict[str, Any]:
        del force
        ws = self._default_workspace_path(workspace_path)
        is_git, dirty_files, _porcelain, diff_stat = await asyncio.to_thread(_git_status_dirty, ws)
        dirty_py = [f for f in dirty_files if f.endswith(".py") and (ws / f).is_file()]

        compile_failures: list[str] = []
        compile_checked = 0
        shadow_cleaned = True
        if is_git and dirty_py:
            shift_id = f"shift_{uuid.uuid4().hex[:8]}"
            shadow_dir = ws / ".kiri_shadow" / shift_id
            try:
                shadow_dir.parent.mkdir(parents=True, exist_ok=True)
                wt_add = await asyncio.to_thread(
                    subprocess.run,
                    ["git", "worktree", "add", "--detach", str(shadow_dir), "HEAD"],
                    cwd=str(ws),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10.0,
                    check=False,
                    **hidden_window_creationflags(),
                )
                if wt_add.returncode == 0:
                    for rel in dirty_py[:15]:
                        src = ws / rel
                        dst = shadow_dir / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                        compile_checked += 1
                        try:
                            py_compile.compile(str(dst), doraise=True)
                        except py_compile.PyCompileError as exc:
                            compile_failures.append(f"{rel}: {exc.msg}")
            except Exception as exc:
                logger.debug("Ghost-shift shadow worktree error: %s", exc)
            finally:
                try:
                    await asyncio.to_thread(
                        subprocess.run,
                        ["git", "worktree", "remove", "--force", str(shadow_dir)],
                        cwd=str(ws),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=8.0,
                        check=False,
                        **hidden_window_creationflags(),
                    )
                except Exception:
                    pass
                shutil.rmtree(shadow_dir, ignore_errors=True)
                if shadow_dir.parent.is_dir():
                    try:
                        if not any(shadow_dir.parent.iterdir()):
                            shadow_dir.parent.rmdir()
                    except OSError:
                        pass
                shadow_cleaned = not shadow_dir.exists()

        # Reconstruct unfinished intent (privacy-filtered)
        recall_snippets: list[str] = []
        recall = self._resolve(self._recall_engine, "recall_engine")
        if recall is not None and hasattr(recall, "summarize_activity"):
            try:
                summary = await asyncio.to_thread(recall.summarize_activity, 6.0)
                if isinstance(summary, Mapping):
                    for app_item in (summary.get("top_apps") or [])[:4]:
                        nm = str(app_item.get("app") or app_item.get("name") or "") if isinstance(app_item, Mapping) else str(app_item)
                        if nm and not check_privacy_blackout(process_name=nm)[0]:
                            recall_snippets.append(nm)
            except Exception:
                pass

        recent_fixes: list[str] = []
        exp = self._resolve(self._experience_engine, "experience_engine")
        if exp is not None and hasattr(exp, "list_fixes"):
            try:
                for fx in (exp.list_fixes(limit=4) or []):
                    sig = str(fx.get("error_signature") or "").strip()
                    if sig:
                        recent_fixes.append(sig[:100])
            except Exception:
                pass

        fallback_summary = (
            f"Checked {compile_checked} dirty Python file(s) in isolated shadow worktree "
            f"({len(compile_failures)} syntax error(s))."
            if compile_checked
            else f"Workspace {ws.name} has {len(dirty_files)} dirty file(s) ready for resume."
        )
        if compile_failures:
            fallback_summary += " Failing: " + "; ".join(compile_failures[:3])

        llm_prompt = (
            "You are Kiri's silent overnight subconscious Steward running on NVIDIA Key-2. "
            "Produce a crisp 3-bullet Return Handover brief (no roleplay, no fluff):\n"
            f"- Workspace: {ws.name}\n"
            f"- Dirty files ({len(dirty_files)}): {', '.join(dirty_files[:12]) or 'none'}\n"
            f"- Diff stat:\n{diff_stat[:600] or '(none)'}\n"
            f"- Shadow py_compile checked: {compile_checked}, failures: {compile_failures[:5]}\n"
            f"- Recent apps: {', '.join(recall_snippets) or 'unknown'}\n"
            f"- Recent error signatures: {', '.join(recent_fixes) or 'none'}"
        )
        llm_res = await self._call_subconscious_llm(llm_prompt, deep=True, max_tokens=500)
        brief_text = llm_res["text"] if (llm_res.get("ok") and llm_res.get("text")) else fallback_summary

        with self._lock:
            self._stats["ghost_shifts_run"] = int(self._stats.get("ghost_shifts_run", 0)) + 1
            pending_count = sum(1 for p in self._proposals if p.get("status") == "pending")
            self._handover = {
                "id": f"ho_{uuid.uuid4().hex[:8]}",
                "ts": self._now_iso(),
                "trigger": trigger,
                "workspace": str(ws),
                "where_you_left_off": f"{len(dirty_files)} uncommitted file(s) in {ws.name}" if dirty_files else f"Clean tree in {ws.name}",
                "ghost_shift_summary": brief_text[:1000],
                "compile_checked": compile_checked,
                "compile_failures": compile_failures,
                "system_handled_count": len(self._ledger),
                "pending_proposals_count": pending_count,
                "resume_prompt": f"Resume {ws.name} from Ghost-Shift handover: {brief_text[:300]}",
                "acked": False,
                "used_model": str(llm_res.get("model") or "local_deterministic"),
            }
        self._persist()
        prop, _ = self._stage_proposal(
            kind="ghost_shift_brief",
            dedupe_key=f"ghost_shift:{ws}",
            title=f"Ghost-Shift handover ready ({ws.name})",
            summary=brief_text[:280],
            payload={"workspace": str(ws), "compile_failures": compile_failures, "resume_prompt": self._handover["resume_prompt"]},
            verified_value=0.80,
            flow_depth=0.15,
        )
        out = {
            "ok": True,
            "workspace": str(ws),
            "compile_checked": compile_checked,
            "compile_failures": compile_failures,
            "shadow_cleaned": shadow_cleaned,
            "handover": dict(self._handover),
            "llm_used": bool(llm_res.get("ok")),
            "proposal": prop,
        }
        self._emit("steward.ghost_shift.finished", out)
        return out

    async def on_user_resumed(self, idle_duration_s: float) -> dict[str, Any]:
        min_idle = float(self._config.get("handover_min_idle_s", 1800.0))
        if float(idle_duration_s) < min_idle:
            return {"ok": True, "skipped": True, "reason": "short_idle"}
        with self._lock:
            has_handover = self._handover is not None
            recent_actions = len(self._ledger)
            pending_props = sum(1 for p in self._proposals if p.get("status") == "pending")
            if not has_handover and recent_actions == 0:
                return {"ok": True, "skipped": True, "reason": "nothing_to_handover"}
            if self._handover is None:
                self._handover = {
                    "id": f"ho_{uuid.uuid4().hex[:8]}",
                    "ts": self._now_iso(),
                    "trigger": "idle_resumed",
                    "workspace": str(self._default_workspace_path()),
                    "where_you_left_off": f"Away for {int(idle_duration_s // 60)}m",
                    "ghost_shift_summary": f"Handled {recent_actions} silent action(s) while you were away.",
                    "compile_checked": 0,
                    "compile_failures": [],
                    "system_handled_count": recent_actions,
                    "pending_proposals_count": pending_props,
                    "resume_prompt": "Catch me up on what Kiri handled while I was away.",
                    "acked": False,
                }
            else:
                self._handover["system_handled_count"] = recent_actions
                self._handover["pending_proposals_count"] = pending_props
                self._handover["acked"] = False
            ho = dict(self._handover)
        self._persist()
        gate = self.evaluate_interruption("handover", verified_value=0.85, flow_depth=0.1)
        self._emit("steward.handover.ready", {"handover": ho, "gate": gate}, priority=Priority.NORMAL)
        if gate["notify"]:
            self._emit(
                "reaction.intent",
                {
                    "rule_id": "steward",
                    "category": "steward_handover",
                    "pose": "copilot",
                    "mood": "copilot",
                    "text": f"Welcome back — {ho['where_you_left_off']}. Handover ready in Command Center.",
                    "priority": int(Priority.LOW),
                    "require_breakpoint": True,
                },
            )
        return {"ok": True, "handover": ho, "notified": gate["notify"]}

    async def on_struggle_signal(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        now_m = self._clock()
        err_txt = str(payload.get("error") or payload.get("message") or payload.get("tool_name") or "error")[:160]
        with self._lock:
            self._error_events.append((now_m, err_txt))
            while self._error_events and (now_m - self._error_events[0][0]) > 1200.0:
                self._error_events.popleft()
            count = len(self._error_events)
            recent_errs = [e[1] for e in list(self._error_events)[-4:]]
        late = _is_late_night(self._now_dt_provider())
        threshold = 2 if late else 3
        if count < threshold:
            return {"ok": True, "triggered": False, "error_count": count}

        cp_res = await self.run_dirty_repo_insurance(force=False, idle_s=float(self._config.get("dirty_checkpoint_idle_s", 900.0)))
        diag = await self._call_subconscious_llm(
            "Diagnose the recurring error pattern in 2 crisp sentences (root cause + next step):\n"
            + "\n".join(f"- {e}" for e in recent_errs),
            deep=False,
            max_tokens=200,
        )
        summary = diag["text"] if (diag.get("ok") and diag.get("text")) else f"Detected {count} recent errors: {recent_errs[-1]}"
        kind = "burnout_takeover" if late else "shadow_fix"
        prop, _ = self._stage_proposal(
            kind=kind,
            dedupe_key=f"struggle:{kind}:{self._today_str()}",
            title="High-friction spiral detected — tree checkpointed" if late else f"Recurring error spike ({count}x)",
            summary=summary[:300],
            payload={"errors": recent_errs, "checkpoint": cp_res.get("checkpoint_id", "")},
            verified_value=0.88 if late else 0.78,
            flow_depth=0.35,
        )
        return {"ok": True, "triggered": True, "error_count": count, "proposal": prop, "checkpoint": cp_res}

    def on_window_changed(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        proc = str(payload.get("process") or payload.get("process_name") or payload.get("app") or "")
        title = str(payload.get("title") or payload.get("window_title") or "")
        url = str(payload.get("url") or "")
        if proc:
            self._last_process_name = proc
        if title:
            self._last_window_title = title
        if url:
            self._last_url = url
        now_m = self._clock()
        if (now_m - self._last_regime_change_mono) < MIN_REGIME_DEBOUNCE_S:
            return {"ok": True, "debounced": True, "regime": self._current_regime}
        next_regime = classify_regime(self._last_process_name, self._last_window_title)
        changed = next_regime != self._current_regime
        if changed:
            self._current_regime = next_regime
            self._last_regime_change_mono = now_m
            self._persist()
            self._emit("steward.regime.changed", {"regime": next_regime, "process": self._last_process_name})
        return {"ok": True, "changed": changed, "regime": self._current_regime}

    # ------------------------------------------------------------------
    # Proposal Actions, Undo & Configuration
    # ------------------------------------------------------------------

    async def approve_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            prop = next((p for p in self._proposals if p.get("id") == proposal_id), None)
            if prop is None:
                return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
            if prop.get("status") != "pending":
                return {"ok": False, "error": f"Proposal already {prop.get('status')}"}
            kind = str(prop.get("kind") or "")
            payload = dict(prop.get("payload") or {})

        action_res: dict[str, Any]
        if kind == "quarantine_clutter":
            files = [Path(str(c["path"])) for c in (payload.get("files") or []) if isinstance(c, Mapping) and c.get("path")]
            action_res = await asyncio.to_thread(self._quarantine_files, files, reason=f"approved_proposal:{proposal_id}")
        elif kind == "reap_process":
            pid = int(payload.get("pid") or 0)
            name = str(payload.get("name") or "")
            ok_kill, detail = await asyncio.to_thread(self._process_killer, pid, name)
            if ok_kill:
                with self._lock:
                    self._stats["processes_reaped"] = int(self._stats.get("processes_reaped", 0)) + 1
                self._record_ledger(
                    ring=1,
                    kind="reap_process",
                    title=f"Terminated {name} (PID {pid})",
                    summary=f"Approved by user ({detail}).",
                    undoable=False,
                    metadata={"pid": pid, "name": name, "proposal_id": proposal_id},
                )
            action_res = {"ok": ok_kill, "detail": detail, "pid": pid, "name": name}
        else:
            action_res = {"ok": True, "acknowledged": True, "kind": kind}

        if not action_res.get("ok"):
            return action_res

        with self._lock:
            prop["status"] = "approved"
            prop["resolved_at"] = self._now_iso()
            self._stats["proposals_approved"] = int(self._stats.get("proposals_approved", 0)) + 1
        self.record_proposal_feedback(proposal_id, accepted=True)
        self._emit("steward.proposal.resolved", {"id": proposal_id, "status": "approved", "result": action_res})
        return {"ok": True, "proposal": dict(prop), "result": action_res}

    def dismiss_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self._lock:
            prop = next((p for p in self._proposals if p.get("id") == proposal_id), None)
            if prop is None:
                return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
            if prop.get("status") != "pending":
                return {"ok": False, "error": f"Proposal already {prop.get('status')}"}
            prop["status"] = "dismissed"
            prop["resolved_at"] = self._now_iso()
            self._stats["proposals_dismissed"] = int(self._stats.get("proposals_dismissed", 0)) + 1
        fb = self.record_proposal_feedback(proposal_id, accepted=False)
        self._emit("steward.proposal.resolved", {"id": proposal_id, "status": "dismissed", "threshold": fb.get("threshold")})
        return {"ok": True, "proposal": dict(prop), "threshold": fb.get("threshold")}

    async def undo_action(self, action_id: str) -> dict[str, Any]:
        with self._lock:
            item = next((a for a in self._ledger if a.get("id") == action_id), None)
            if item is None:
                return {"ok": False, "error": f"Action not found: {action_id}"}
            if not item.get("undoable"):
                return {"ok": False, "error": "This action is not undoable"}
            if item.get("undone"):
                return {"ok": False, "error": "Action was already undone"}
            manifest_path = Path(str((item.get("metadata") or {}).get("manifest_path") or ""))

        if not manifest_path.is_file():
            return {"ok": False, "error": f"Quarantine manifest missing: {manifest_path}"}

        def _restore_sync() -> list[str]:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            restored: list[str] = []
            for entry in manifest.get("items") or []:
                q_path = Path(str(entry.get("quarantined_path") or ""))
                orig_path = Path(str(entry.get("original_path") or ""))
                if not q_path.is_file():
                    continue
                orig_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(q_path), str(orig_path))
                restored.append(str(orig_path))
            manifest["undone"] = True
            manifest["undone_at"] = self._now_iso()
            _write_json_atomic(manifest_path, manifest)
            return restored

        restored_paths = await asyncio.to_thread(_restore_sync)
        with self._lock:
            item["undone"] = True
            item["undone_at"] = self._now_iso()
            self._stats["actions_undone"] = int(self._stats.get("actions_undone", 0)) + 1
        self._persist()
        self._emit("steward.action.undone", {"action_id": action_id, "restored": restored_paths})
        return {"ok": True, "action_id": action_id, "restored": restored_paths}

    def ack_handover(self) -> dict[str, Any]:
        with self._lock:
            if self._handover is None:
                return {"ok": True, "handover": None}
            self._handover["acked"] = True
            self._handover["acked_at"] = self._now_iso()
            ho = dict(self._handover)
        self._persist()
        self._emit("steward.handover.acked", {"handover": ho})
        return {"ok": True, "handover": ho}

    async def run_sweep(
        self,
        *,
        kind: str = "all",
        workspace_path: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        k = str(kind or "all").strip().lower()
        if self._running_sweep and not force:
            return {"ok": True, "skipped": True, "reason": "sweep_already_running"}
        self._running_sweep = True
        results: dict[str, Any] = {}
        try:
            if k in ("all", "repo", "checkpoint"):
                results["repo_insurance"] = await self.run_dirty_repo_insurance(workspace_path, force=force)
            if k in ("all", "downloads", "temp"):
                results["downloads"] = await self.scan_downloads_and_temp()
            if k in ("all", "system", "pressure"):
                results["system_pressure"] = await self.inspect_system_pressure()
            if k in ("ghost_shift", "ghost") or (k == "all" and force and bool(self._config.get("ghost_shift_enabled", True))):
                results["ghost_shift"] = await self.run_ghost_shift(workspace_path, trigger="manual_sweep", force=force)
            return {"ok": True, "kind": k, "results": results, "status": self.get_status()}
        finally:
            self._running_sweep = False

    def configure(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            for k in (
                "enabled",
                "auto_quarantine_temp",
                "auto_reap_orphans",
                "ghost_shift_enabled",
            ):
                if k in kwargs and kwargs[k] is not None:
                    self._config[k] = bool(kwargs[k])
            if "cadence_s" in kwargs and kwargs["cadence_s"] is not None:
                self._config["cadence_s"] = max(30.0, float(kwargs["cadence_s"]))
            if "max_rpm" in kwargs and kwargs["max_rpm"] is not None:
                self._config["max_rpm"] = max(1, int(kwargs["max_rpm"]))
            if "daily_call_cap" in kwargs and kwargs["daily_call_cap"] is not None:
                self._config["daily_call_cap"] = max(1, int(kwargs["daily_call_cap"]))
            if "dirty_checkpoint_idle_s" in kwargs and kwargs["dirty_checkpoint_idle_s"] is not None:
                self._config["dirty_checkpoint_idle_s"] = max(60.0, float(kwargs["dirty_checkpoint_idle_s"]))
            if "handover_min_idle_s" in kwargs and kwargs["handover_min_idle_s"] is not None:
                self._config["handover_min_idle_s"] = max(60.0, float(kwargs["handover_min_idle_s"]))
            if "stale_temp_age_hours" in kwargs and kwargs["stale_temp_age_hours"] is not None:
                self._config["stale_temp_age_hours"] = max(24.0, float(kwargs["stale_temp_age_hours"]))
        self._persist()
        self._wake_event.set()
        st = self.get_status()
        self._emit("steward.config.updated", {"config": st["config"]})
        return st

    def get_status(self) -> dict[str, Any]:
        now_m = self._clock()
        with self._lock:
            self._roll_daily_stats_locked()
            rpm_used = sum(1 for ts in self._rpm_window if (now_m - ts) < 60.0)
            pending = [dict(p) for p in reversed(self._proposals) if p.get("status") == "pending"]
            recent_ledger = [dict(a) for a in reversed(self._ledger[-25:])]
            ho = dict(self._handover) if isinstance(self._handover, Mapping) else None
            return {
                "enabled": bool(self._config.get("enabled", True)),
                "daemon_active": bool(self._task is not None and not self._task.done()),
                "running_sweep": self._running_sweep,
                "key_lane": "steward",
                "fast_model": STEWARD_LIGHTNING_MODEL,
                "deep_model": STEWARD_DEEP_MODEL,
                "current_regime": self._current_regime,
                "rpm_used": rpm_used,
                "config": dict(self._config),
                "stats": dict(self._stats),
                "thresholds": dict(self._thresholds),
                "pending_proposals": pending,
                "recent_ledger": recent_ledger,
                "handover": ho,
            }


def register_steward_tools(registry: ToolRegistry, steward: StewardEngine) -> None:
    """Register Autonomous Steward inspection, sweep, and action tools."""

    async def _steward_status(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        st = steward.get_status()
        return ToolResult(ok=True, output=json.dumps({"ok": True, "status": st}, ensure_ascii=False, indent=2), summary="Steward status")

    async def _steward_run_sweep(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        kind = str(args.get("kind") or "all").strip().lower()
        force = bool(args.get("force", True))
        ws = str(args.get("workspace_path") or getattr(ctx, "active_workspace_path", "") or "").strip() or None
        res = await steward.run_sweep(kind=kind, workspace_path=ws, force=force)
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, indent=2),
            summary=f"Steward sweep ({kind})",
        )

    async def _steward_act(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if action == "approve":
            res = await steward.approve_proposal(str(args.get("id") or ""))
        elif action == "dismiss":
            res = steward.dismiss_proposal(str(args.get("id") or ""))
        elif action == "undo":
            res = await steward.undo_action(str(args.get("id") or ""))
        elif action == "ack_handover":
            res = steward.ack_handover()
        elif action == "configure":
            cfg_patch = args.get("config") if isinstance(args.get("config"), Mapping) else {}
            res = {"ok": True, "status": steward.configure(**dict(cfg_patch))}
        else:
            res = {"ok": False, "error": f"Unknown steward action: {action}"}
        return ToolResult(
            ok=bool(res.get("ok", False)),
            output=json.dumps(res, ensure_ascii=False, indent=2),
            summary=f"Steward action: {action}",
        )

    registry.register(
        ToolSpec(
            name="steward_status",
            description="Inspect Autonomous Steward status, Key-2 subconscious budget/RPM, pending Ring-1 proposals, handled-for-you undoable ledger, and Morning Handover brief.",
            parameters={"type": "object", "properties": {}},
            tier=ToolTier.READ_ONLY,
            source="steward",
            handler=_steward_status,
        )
    )
    registry.register(
        ToolSpec(
            name="steward_run_sweep",
            description="Run an Autonomous Steward sweep (all, repo, downloads, system, or ghost_shift) using the isolated Key-2 subconscious lane.",
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["all", "repo", "downloads", "system", "ghost_shift"]},
                    "workspace_path": {"type": "string"},
                    "force": {"type": "boolean"},
                },
            },
            tier=ToolTier.SAFE_WRITE,
            source="steward",
            handler=_steward_run_sweep,
        )
    )
    registry.register(
        ToolSpec(
            name="steward_act",
            description="Approve or dismiss a Steward Ring-1 proposal, undo a reversible quarantine action, acknowledge the handover brief, or update Steward settings.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["approve", "dismiss", "undo", "ack_handover", "configure"]},
                    "id": {"type": "string"},
                    "config": {"type": "object"},
                },
                "required": ["action"],
            },
            tier=ToolTier.SAFE_WRITE,
            source="steward",
            handler=_steward_act,
        )
    )
