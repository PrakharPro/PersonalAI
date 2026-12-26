from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent

EXIT_UPGRADE_RESTART = 42
DEFAULT_VERIFY_TIMEOUT_S = 45.0
EXTERNAL_OVERLAY_ENV = "DESKTOP_FRIEND_EXTERNAL_OVERLAY"
WS_PORT_ENV = "DESKTOP_FRIEND_WS_PORT"

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

logger = logging.getLogger("desktop_friend.launcher")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hidden_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def assert_git_repo_root(expected_root: Path) -> Path:
    """Confirm `git rev-parse --show-toplevel` resolves strictly to `expected_root`."""
    expected = Path(expected_root).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(expected),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
        **_hidden_window_kwargs(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Not a valid git repository at {expected}: {detail}")
    actual_raw = (proc.stdout or "").strip()
    if not actual_raw:
        raise RuntimeError(f"git rev-parse --show-toplevel returned empty output for {expected}")
    actual = Path(actual_raw).resolve()
    same = False
    try:
        same = os.path.samefile(expected, actual)
    except OSError:
        same = os.path.normcase(str(expected)) == os.path.normcase(str(actual))
    if not same:
        raise RuntimeError(
            f"Git repository root mismatch: expected {expected}, got {actual}. "
            "Refusing destructive git operation."
        )
    return actual


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to `path` via temp sibling + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    encoded = json.dumps(dict(payload), ensure_ascii=True, indent=2, sort_keys=True) + "\n"
    tmp_path.write_text(encoded, encoding="utf-8")
    os.replace(tmp_path, target)


def read_json_dict(path: Path) -> dict[str, Any] | None:
    target = Path(path)
    if not target.is_file():
        return None
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    return dict(loaded) if isinstance(loaded, Mapping) else None


def _load_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return dict(data) if isinstance(data, Mapping) else {}


def _resolve_verify_timeout_s(
    cfg: Mapping[str, Any],
    explicit_timeout_s: float | None = None,
) -> float:
    if explicit_timeout_s is not None:
        return max(0.5, float(explicit_timeout_s))
    for section in ("rsi", "app"):
        sec_cfg = cfg.get(section)
        if not isinstance(sec_cfg, Mapping):
            continue
        raw_val = sec_cfg.get("verify_timeout_s")
        if raw_val is None or isinstance(raw_val, bool):
            continue
        try:
            parsed = float(raw_val)
        except (TypeError, ValueError):
            continue
        if math.isnan(parsed) or math.isinf(parsed) or parsed <= 0.0:
            continue
        return max(0.5, parsed)
    return DEFAULT_VERIFY_TIMEOUT_S


def _resolve_ws_endpoint(cfg: Mapping[str, Any], env: Mapping[str, str] | None = None) -> tuple[str, int]:
    ws_cfg = cfg.get("ws", {}) if isinstance(cfg.get("ws"), Mapping) else {}
    host = str(ws_cfg.get("host", "127.0.0.1") or "127.0.0.1").strip()
    port = int(ws_cfg.get("port", 8765))
    env_map = os.environ if env is None else env
    raw_port = str(env_map.get(WS_PORT_ENV, "") or "").strip()
    if raw_port:
        try:
            parsed = int(raw_port)
            if 0 <= parsed <= 65535:
                port = parsed
        except ValueError:
            pass
    return host, port


def _terminate_proc(proc: subprocess.Popen[Any] | None, *, wait_s: float = 2.0) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        # On Windows, .venv\Scripts\pythonw.exe is a shim parent spawning the real Python child.
        # Kill the entire process tree via taskkill /T /F so no orphaned child pythonw.exe survives.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=max(2.0, float(wait_s)),
                check=False,
                **_hidden_window_kwargs(),
            )
            try:
                proc.wait(timeout=wait_s)
                return
            except subprocess.TimeoutExpired:
                pass
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=wait_s)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
        proc.wait(timeout=1.5)
    except Exception:
        pass


class _StderrTailCollector:
    """Drain child stderr on a tiny daemon thread so pipes never fill and we keep a bounded tail."""

    def __init__(self, stream: Any, *, max_lines: int = 80, mirror: bool = True) -> None:
        self._stream = stream
        self._mirror = mirror
        self._lines: deque[str] = deque(maxlen=max(1, int(max_lines)))
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, name="launcher-stderr-drain", daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        try:
            for raw in iter(self._stream.readline, b""):
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace")
                with self._lock:
                    self._lines.append(text.rstrip("\r\n"))
                if self._mirror:
                    try:
                        sys.stderr.write(text)
                        sys.stderr.flush()
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                self._stream.close()
            except Exception:
                pass

    def join(self, timeout: float = 1.0) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def tail(self, max_chars: int = 2000) -> str:
        with self._lock:
            joined = "\n".join(self._lines)
        if len(joined) > max_chars:
            return joined[-max_chars:]
        return joined


class UpgradeSupervisor:
    """Stdlib-only watchdog supervisor enabling zero-blink backend hot-swaps and rollback."""

    def __init__(
        self,
        *,
        repo_root: Path = PROJECT_ROOT,
        config_path: Path | None = None,
        python_executable: str | None = None,
        main_script: Path | None = None,
        overlay_script: Path | None = None,
        upgrade_state_path: Path | None = None,
        rollback_log_path: Path | None = None,
        verify_timeout_s: float | None = None,
        no_overlay: bool = False,
        extra_main_args: Sequence[str] = (),
        extra_env: Mapping[str, str] | None = None,
        mirror_stderr: bool = True,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.config_path = (
            Path(config_path).resolve()
            if config_path is not None
            else (self.repo_root / "plugins.toml")
        )
        self.python_executable = str(python_executable or sys.executable)
        self.main_script = (
            Path(main_script).resolve()
            if main_script is not None
            else (self.repo_root / "main.py")
        )
        self.overlay_script = (
            Path(overlay_script).resolve()
            if overlay_script is not None
            else (self.repo_root / "ui" / "overlay.py")
        )
        self.upgrade_state_path = (
            Path(upgrade_state_path).resolve()
            if upgrade_state_path is not None
            else (self.repo_root / "data" / "upgrade_state.json")
        )
        self.rollback_log_path = (
            Path(rollback_log_path).resolve()
            if rollback_log_path is not None
            else (self.repo_root / "data" / "rsi_last_rollback.json")
        )
        self.crash_log_path: Path = self.repo_root / "data" / "launcher_crash.log"
        self._explicit_verify_timeout_s: float | None = (
            max(0.5, float(verify_timeout_s)) if verify_timeout_s is not None else None
        )
        self.verify_timeout_s = _resolve_verify_timeout_s(
            _load_toml(self.config_path),
            self._explicit_verify_timeout_s,
        )
        self.no_overlay = bool(no_overlay)
        self.extra_main_args = tuple(str(a) for a in extra_main_args)
        self.extra_env = dict(extra_env or {})
        self.mirror_stderr = bool(mirror_stderr)

        self._stop_requested = False
        self._overlay_proc: subprocess.Popen[Any] | None = None
        self._overlay_respawn_attempts = 0
        self._overlay_next_respawn_at = 0.0
        self._overlay_last_started_at = 0.0
        self._backend_proc: subprocess.Popen[Any] | None = None
        self.rollback_count = 0
        self.restart_count = 0

    def _append_crash_log(
        self,
        *,
        rc: int,
        stderr_tail: str,
        reason: str,
        upgrade_state: dict[str, Any] | None = None,
    ) -> None:
        """Persist unexpected backend exit diagnostics even under pythonw.exe (no stderr)."""
        try:
            self.crash_log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.crash_log_path.is_file() and self.crash_log_path.stat().st_size > 256 * 1024:
                raw = self.crash_log_path.read_bytes()
                self.crash_log_path.write_bytes(raw[-(128 * 1024):])
            state_json = (
                json.dumps(upgrade_state, ensure_ascii=True, sort_keys=True)
                if upgrade_state is not None
                else "null"
            )
            body = (stderr_tail or "").strip() or "(empty stderr)"
            entry = (
                f"=== {_utc_now_iso()} | rc={int(rc)} | reason={reason} ===\n"
                f"upgrade_state: {state_json}\n"
                f"{body}\n\n"
            )
            with self.crash_log_path.open("a", encoding="utf-8") as fh:
                fh.write(entry)
        except OSError:
            pass

    def _build_child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self.extra_env)
        env[EXTERNAL_OVERLAY_ENV] = "1"
        return env

    def _should_manage_overlay(self, cfg: Mapping[str, Any]) -> bool:
        if self.no_overlay:
            return False
        app_cfg = cfg.get("app", {}) if isinstance(cfg.get("app"), Mapping) else {}
        if not bool(app_cfg.get("auto_launch_overlay", True)):
            return False
        return self.overlay_script.is_file()

    def _start_overlay_if_needed(self, cfg: Mapping[str, Any], env: Mapping[str, str]) -> None:
        if self.no_overlay:
            return
        app_cfg = cfg.get("app", {}) if isinstance(cfg.get("app"), Mapping) else {}
        if not bool(app_cfg.get("auto_launch_overlay", True)):
            return
        if not self.overlay_script.is_file():
            logger.warning("Overlay script not found at %s; skipping overlay launch", self.overlay_script)
            return
        ws_host, ws_port = _resolve_ws_endpoint(cfg, env)
        cmd = [
            self.python_executable,
            str(self.overlay_script),
            "--ws-url",
            f"ws://{ws_host}:{ws_port}",
            "--config",
            str(self.config_path),
        ]
        self._overlay_proc = subprocess.Popen(
            cmd,
            cwd=str(self.repo_root),
            env=dict(env),
            **_hidden_window_kwargs(),
        )
        self._overlay_last_started_at = time.monotonic()
        logger.info("Supervisor launched overlay process (pid=%d)", self._overlay_proc.pid)

    def _maybe_respawn_overlay(self, cfg: Mapping[str, Any], env: Mapping[str, str]) -> None:
        if self._stop_requested or not self._should_manage_overlay(cfg):
            return
        proc = self._overlay_proc
        if proc is not None and proc.poll() is None:
            if self._overlay_respawn_attempts > 0 and (time.monotonic() - self._overlay_last_started_at) >= 60.0:
                self._overlay_respawn_attempts = 0
            return
        now = time.monotonic()
        if proc is not None:
            rc = proc.poll()
            self._overlay_proc = None
            if rc == 0:
                # Clean user-initiated quit (Quit Kiri / overlay window closed): never resurrect!
                logger.info("Overlay process exited cleanly (rc=0); stopping supervisor and backend")
                self._stop_requested = True
                return
            if (now - self._overlay_last_started_at) >= 60.0:
                self._overlay_respawn_attempts = 0
            delay_s = min(30.0, 2.0 ** min(self._overlay_respawn_attempts, 5))
            self._overlay_respawn_attempts += 1
            self._overlay_next_respawn_at = now + delay_s
            logger.warning(
                "Overlay process exited unexpectedly (rc=%s); scheduling respawn in %.1fs (attempt %d)",
                rc,
                delay_s,
                self._overlay_respawn_attempts,
            )
            return
        if now < self._overlay_next_respawn_at:
            return
        self._start_overlay_if_needed(cfg, env)

    def _has_pending_unverified_upgrade(self) -> dict[str, Any] | None:
        state = read_json_dict(self.upgrade_state_path)
        if state is None:
            return None
        if bool(state.get("verified", False)):
            return None
        return state

    def _clear_upgrade_state(self) -> None:
        try:
            self.upgrade_state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _perform_rollback(
        self,
        upgrade_state: Mapping[str, Any],
        *,
        reason: str,
        stderr_tail: str,
    ) -> bool:
        raw_backup_dir = str(upgrade_state.get("backup_dir", "") or "").strip()
        if raw_backup_dir:
            backup_path = Path(raw_backup_dir)
            if backup_path.is_dir():
                try:
                    from core.tools.self_guard import restore_backup_dir

                    restored_files = restore_backup_dir(backup_path, repo_root=self.repo_root)
                except Exception as exc:
                    logger.error("Rollback from backup_dir %s failed: %s", backup_path, exc)
                    return False

                self._clear_upgrade_state()
                record = {
                    "event": "rsi_rollback",
                    "run_id": upgrade_state.get("run_id"),
                    "rollback_sha": str(upgrade_state.get("rollback_sha", "") or ""),
                    "backup_dir": raw_backup_dir,
                    "restored_files": restored_files,
                    "target_branch": str(upgrade_state.get("target_branch", "") or ""),
                    "started_at": str(upgrade_state.get("started_at", "") or ""),
                    "rolled_back_at": _utc_now_iso(),
                    "reason": str(reason),
                    "stderr_tail": str(stderr_tail or "")[-2000:],
                }
                write_json_atomic(self.rollback_log_path, record)
                self.rollback_count += 1
                logger.warning(
                    "Restored %d file(s) from self-edit backup %s after failed boot (%s)",
                    len(restored_files),
                    backup_path.name,
                    reason,
                )
                return True

        rollback_sha = str(upgrade_state.get("rollback_sha", "") or "").strip()
        if not _GIT_SHA_RE.fullmatch(rollback_sha):
            logger.error("Invalid rollback_sha %r in %s; cannot run git reset", rollback_sha, self.upgrade_state_path)
            self._clear_upgrade_state()
            return False

        assert_git_repo_root(self.repo_root)
        proc = subprocess.run(
            ["git", "reset", "--hard", rollback_sha],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
            **_hidden_window_kwargs(),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            logger.error("Rollback git reset --hard %s failed: %s", rollback_sha, err)
            return False

        self._clear_upgrade_state()
        record = {
            "event": "rsi_rollback",
            "run_id": upgrade_state.get("run_id"),
            "rollback_sha": rollback_sha,
            "target_branch": str(upgrade_state.get("target_branch", "") or ""),
            "started_at": str(upgrade_state.get("started_at", "") or ""),
            "rolled_back_at": _utc_now_iso(),
            "reason": str(reason),
            "stderr_tail": str(stderr_tail or "")[-2000:],
        }
        write_json_atomic(self.rollback_log_path, record)
        self.rollback_count += 1
        logger.warning(
            "Rolled back repository to %s after failed upgrade (%s)",
            rollback_sha[:12],
            reason,
        )
        return True

    def _spawn_backend(self, env: Mapping[str, str]) -> tuple[subprocess.Popen[bytes], _StderrTailCollector]:
        cmd = [
            self.python_executable,
            str(self.main_script),
            "--config",
            str(self.config_path),
            "--external-overlay",
            *self.extra_main_args,
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.repo_root),
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_hidden_window_kwargs(),
        )
        assert proc.stdout is not None
        collector = _StderrTailCollector(proc.stdout, mirror=self.mirror_stderr)
        self._backend_proc = proc
        return proc, collector

    def run(self) -> int:
        cfg = _load_toml(self.config_path)
        self.verify_timeout_s = _resolve_verify_timeout_s(cfg, self._explicit_verify_timeout_s)
        env = self._build_child_env()
        self._start_overlay_if_needed(cfg, env)

        def _handle_signal(_signum: int, _frame: Any) -> None:
            self._stop_requested = True
            proc = self._backend_proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        is_main_thread = threading.current_thread() is threading.main_thread()
        if is_main_thread:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        consecutive_rollbacks = 0
        try:
            while not self._stop_requested:
                pending_upgrade = self._has_pending_unverified_upgrade()
                proc, stderr_collector = self._spawn_backend(env)

                timed_out_unverified = False
                if pending_upgrade is not None:
                    deadline = time.monotonic() + self.verify_timeout_s
                    while proc.poll() is None and not self._stop_requested:
                        self._maybe_respawn_overlay(cfg, env)
                        cur_state = read_json_dict(self.upgrade_state_path)
                        if cur_state is None or bool(cur_state.get("verified", False)):
                            pending_upgrade = None
                            consecutive_rollbacks = 0
                            break
                        if time.monotonic() >= deadline:
                            timed_out_unverified = True
                            break
                        time.sleep(0.15)

                    if timed_out_unverified and proc.poll() is None:
                        _terminate_proc(proc, wait_s=2.0)

                while proc.poll() is None and not self._stop_requested:
                    self._maybe_respawn_overlay(cfg, env)
                    time.sleep(0.25)
                if self._stop_requested and proc.poll() is None:
                    # Give backend a brief grace period to finish saving state if quit_app was received,
                    # then force-terminate the full process tree so Kiri never hangs open on quit.
                    try:
                        proc.wait(timeout=4.0)
                    except subprocess.TimeoutExpired:
                        logger.warning("Backend did not exit within 4.0s after user quit; terminating process tree")
                        _terminate_proc(proc, wait_s=2.0)
                rc = proc.wait()
                stderr_collector.join(timeout=1.0)
                stderr_tail = stderr_collector.tail()
                self._backend_proc = None

                if self._stop_requested:
                    return 0

                if rc == EXIT_UPGRADE_RESTART:
                    self.restart_count += 1
                    logger.info(
                        "Backend exited with code %d (upgrade restart); hot-swapping with overlay intact",
                        EXIT_UPGRADE_RESTART,
                    )
                    continue

                exited_upgrade = read_json_dict(self.upgrade_state_path)
                if (
                    pending_upgrade is None
                    and exited_upgrade is not None
                    and not bool(exited_upgrade.get("verified", False))
                    and rc != 0
                ):
                    self._append_crash_log(
                        rc=int(rc),
                        stderr_tail=stderr_tail,
                        reason="teardown_exception_during_staged_hotswap",
                        upgrade_state=exited_upgrade,
                    )
                    logger.warning(
                        "Backend exited with code %d after staging an unverified upgrade; "
                        "continuing into hot-swap respawn for verification/rollback",
                        rc,
                    )
                    self.restart_count += 1
                    continue

                if pending_upgrade is not None:
                    cur_state = exited_upgrade
                    still_unverified = cur_state is not None and not bool(cur_state.get("verified", False))
                    if timed_out_unverified or (still_unverified and rc != 0):
                        reason = (
                            f"New backend did not verify startup within {self.verify_timeout_s:.1f}s"
                            if timed_out_unverified
                            else f"New backend exited with code {rc} before startup verification"
                        )
                        self._append_crash_log(
                            rc=int(rc),
                            stderr_tail=stderr_tail,
                            reason=reason,
                            upgrade_state=cur_state or pending_upgrade,
                        )
                        if consecutive_rollbacks >= 1:
                            logger.error("Rollback boot also failed (rc=%d); aborting supervisor", rc)
                            self._clear_upgrade_state()
                            return rc if rc != 0 else 1
                        if self._perform_rollback(
                            cur_state or pending_upgrade,
                            reason=reason,
                            stderr_tail=stderr_tail,
                        ):
                            consecutive_rollbacks += 1
                            continue
                        return rc if rc != 0 else 1

                if rc != 0:
                    self._append_crash_log(
                        rc=int(rc),
                        stderr_tail=stderr_tail,
                        reason="unexpected_backend_exit",
                        upgrade_state=exited_upgrade,
                    )

                return int(rc)
            return 0
        finally:
            if is_main_thread:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)
            _terminate_proc(self._backend_proc, wait_s=2.0)
            self._backend_proc = None
            _terminate_proc(self._overlay_proc, wait_s=2.0)
            self._overlay_proc = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Desktop Friend Zero-Blink Upgrade Supervisor")
    parser.add_argument(
        "--config",
        default=str(PROJECT_ROOT / "plugins.toml"),
        help="Path to plugins.toml",
    )
    parser.add_argument("--no-overlay", action="store_true", help="Do not launch ui/overlay.py")
    parser.add_argument("--debug-events", action="store_true", help="Forward --debug-events to main.py")
    parser.add_argument("--log-level", default=None, help="Forward --log-level to main.py")
    parser.add_argument(
        "--verify-timeout",
        type=float,
        default=None,
        help="Seconds to wait for upgraded main.py to mark upgrade_state.json verified=true (overrides plugins.toml [rsi].verify_timeout_s; default 45.0s)",
    )
    args = parser.parse_args(argv)

    level = getattr(logging, str(args.log_level or "INFO").upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    extra_args: list[str] = []
    if args.debug_events:
        extra_args.append("--debug-events")
    if args.log_level:
        extra_args.extend(["--log-level", str(args.log_level)])

    supervisor = UpgradeSupervisor(
        repo_root=PROJECT_ROOT,
        config_path=Path(args.config).resolve(),
        verify_timeout_s=args.verify_timeout,
        no_overlay=args.no_overlay,
        extra_main_args=extra_args,
    )
    return supervisor.run()


if __name__ == "__main__":
    raise SystemExit(main())
