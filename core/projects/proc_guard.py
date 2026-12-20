from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import logging
import os
import signal
import sys

from core.tools.workspace import hidden_window_creationflags

logger = logging.getLogger(__name__)

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


if sys.platform == "win32":

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class ProcessTreeGuard:
    """Process-tree lifecycle guard: releases cleanly on normal exit, kills tree only on abort/crash."""

    def __init__(self) -> None:
        self.pid: int | None = None
        self._job_handle: int | None = None
        self._proc_handle: int | None = None

    def attach(self, pid: int | None) -> None:
        if pid is None:
            return
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return
        if pid_int <= 0:
            return
        self.pid = pid_int

        if sys.platform != "win32":
            return

        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok_set = kernel32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFO,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok_set:
                kernel32.CloseHandle(job)
                return

            proc_h = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid_int)
            if not proc_h:
                kernel32.CloseHandle(job)
                return

            ok_assign = kernel32.AssignProcessToJobObject(job, proc_h)
            if not ok_assign:
                kernel32.CloseHandle(proc_h)
                kernel32.CloseHandle(job)
                return

            self._job_handle = int(job)
            self._proc_handle = int(proc_h)
        except Exception:
            logger.debug("ProcessTreeGuard.attach failed for pid=%s", pid_int, exc_info=True)

    def release(self) -> None:
        """Detach and close Win32 handles after clean process exit without killing child daemons."""
        if sys.platform != "win32":
            self.pid = None
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            if self._job_handle:
                # Clear KILL_ON_JOB_CLOSE before closing handle on normal completion
                info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = 0
                try:
                    kernel32.SetInformationJobObject(
                        wintypes.HANDLE(self._job_handle),
                        _JOB_OBJECT_EXTENDED_LIMIT_INFO,
                        ctypes.byref(info),
                        ctypes.sizeof(info),
                    )
                except Exception:
                    pass
            if self._proc_handle:
                kernel32.CloseHandle(wintypes.HANDLE(self._proc_handle))
                self._proc_handle = None
            if self._job_handle:
                kernel32.CloseHandle(wintypes.HANDLE(self._job_handle))
                self._job_handle = None
        except Exception:
            self._proc_handle = None
            self._job_handle = None
        self.pid = None

    async def kill_tree(self, *, timeout_s: float = 5.0) -> None:
        """Kill root process and all descendants via taskkill /T /F + TerminateJobObject."""
        eff_timeout = max(0.5, float(timeout_s))
        if sys.platform == "win32":
            if self.pid is not None and self.pid > 0:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "taskkill.exe",
                        "/PID",
                        str(self.pid),
                        "/T",
                        "/F",
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        **hidden_window_creationflags(),
                    )
                    try:
                        await asyncio.wait_for(proc.communicate(), timeout=eff_timeout)
                    except TimeoutError:
                        try:
                            proc.kill()
                            await proc.wait()
                        except Exception:
                            pass
                except OSError:
                    pass

            try:
                kernel32 = ctypes.windll.kernel32
                kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
                kernel32.TerminateJobObject.restype = wintypes.BOOL
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                if self._job_handle:
                    try:
                        kernel32.TerminateJobObject(wintypes.HANDLE(self._job_handle), 1)
                    finally:
                        kernel32.CloseHandle(wintypes.HANDLE(self._job_handle))
                        self._job_handle = None
                if self._proc_handle:
                    kernel32.CloseHandle(wintypes.HANDLE(self._proc_handle))
                    self._proc_handle = None
            except Exception:
                self._job_handle = None
                self._proc_handle = None
        else:
            if self.pid is not None and self.pid > 0:
                try:
                    pgid = os.getpgid(self.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    try:
                        os.kill(self.pid, signal.SIGKILL)
                    except OSError:
                        pass
        self.pid = None
