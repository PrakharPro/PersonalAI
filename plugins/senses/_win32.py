from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

logger = logging.getLogger(__name__)

# WinEvent constants
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
EVENT_OBJECT_NAMECHANGE = 0x800C

WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

OBJID_WINDOW = 0x0000
CHILDID_SELF = 0x0000

PM_NOREMOVE = 0x0000
WM_QUIT = 0x0012
WM_APP_SET_LOCATION_THREAD = 0x8001
WM_APP_SET_NAMECHANGE_THREAD = 0x8002

# SHQueryUserNotificationState constants
QUNS_NOT_PRESENT = 1
QUNS_BUSY = 2
QUNS_RUNNING_D3D_FULL_SCREEN = 3
QUNS_PRESENTATION_MODE = 4
QUNS_ACCEPTS_NOTIFICATIONS = 5
QUNS_QUIET_TIME = 6
QUNS_APP = 7

# Window styles / DWM / Monitor / Process constants
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 1
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

SHELL_WINDOW_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "TaskListThumbnailWnd",
    }
)


@dataclass(frozen=True, slots=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True, slots=True)
class WindowInfo:
    hwnd: int
    pid: int
    tid: int
    process: str
    title: str
    class_name: str


@dataclass(frozen=True, slots=True)
class PowerStatus:
    ac_online: bool | None
    battery_percent: int | None
    has_battery: bool
    charging: bool


@dataclass(frozen=True, slots=True)
class SystemCpuTimes:
    idle: int
    kernel: int
    user: int


@dataclass(frozen=True, slots=True)
class MemoryStatus:
    percent_used: float
    total_mb: float
    avail_mb: float


if sys.platform == "win32":
    LONG_PTR = ctypes.c_ssize_t
    HANDLE = ctypes.c_void_p
    HWND = ctypes.c_void_p
    HMODULE = ctypes.c_void_p
    HMONITOR = ctypes.c_void_p
    HWINEVENTHOOK = ctypes.c_void_p
    DWORD = wt.DWORD
    BOOL = wt.BOOL
    INT = wt.INT
    UINT = wt.UINT
    LONG = wt.LONG

    WINEVENTPROC = ctypes.WINFUNCTYPE(
        None,
        HWINEVENTHOOK,
        DWORD,
        HWND,
        LONG,
        LONG,
        DWORD,
        DWORD,
    )

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", LONG),
            ("top", LONG),
            ("right", LONG),
            ("bottom", LONG),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", DWORD),
        ]

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", UINT),
            ("dwTime", DWORD),
        ]

    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_ubyte),
            ("BatteryFlag", ctypes.c_ubyte),
            ("BatteryLifePercent", ctypes.c_ubyte),
            ("SystemStatusFlag", ctypes.c_ubyte),
            ("BatteryLifeTime", DWORD),
            ("BatteryFullLifeTime", DWORD),
        ]

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", DWORD),
            ("dwHighDateTime", DWORD),
        ]

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", DWORD),
            ("dwMemoryLoad", DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    WNDENUMPROC = ctypes.WINFUNCTYPE(BOOL, HWND, wt.LPARAM)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", DWORD),
            ("biWidth", LONG),
            ("biHeight", LONG),
            ("biPlanes", wt.WORD),
            ("biBitCount", wt.WORD),
            ("biCompression", DWORD),
            ("biSizeImage", DWORD),
            ("biXPelsPerMeter", LONG),
            ("biYPelsPerMeter", LONG),
            ("biClrUsed", DWORD),
            ("biClrImportant", DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", DWORD * 3),
        ]

    # 64-bit safe prototypes
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = BOOL

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = HWND

    user32.GetDesktopWindow.argtypes = []
    user32.GetDesktopWindow.restype = HWND

    user32.GetShellWindow.argtypes = []
    user32.GetShellWindow.restype = HWND

    user32.GetWindowTextLengthW.argtypes = [HWND]
    user32.GetWindowTextLengthW.restype = INT

    user32.GetWindowTextW.argtypes = [HWND, wt.LPWSTR, INT]
    user32.GetWindowTextW.restype = INT

    user32.GetClassNameW.argtypes = [HWND, wt.LPWSTR, INT]
    user32.GetClassNameW.restype = INT

    user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(DWORD)]
    user32.GetWindowThreadProcessId.restype = DWORD

    user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = BOOL

    user32.IsWindowVisible.argtypes = [HWND]
    user32.IsWindowVisible.restype = BOOL

    user32.IsIconic.argtypes = [HWND]
    user32.IsIconic.restype = BOOL

    user32.IsZoomed.argtypes = [HWND]
    user32.IsZoomed.restype = BOOL

    user32.GetWindowLongW.argtypes = [HWND, INT]
    user32.GetWindowLongW.restype = LONG

    user32.GetWindowLongPtrW.argtypes = [HWND, INT]
    user32.GetWindowLongPtrW.restype = LONG_PTR

    user32.SetWindowLongPtrW.argtypes = [HWND, INT, LONG_PTR]
    user32.SetWindowLongPtrW.restype = LONG_PTR

    user32.SetWindowPos.argtypes = [HWND, HWND, INT, INT, INT, INT, UINT]
    user32.SetWindowPos.restype = BOOL

    user32.MonitorFromWindow.argtypes = [HWND, DWORD]
    user32.MonitorFromWindow.restype = HMONITOR

    user32.GetMonitorInfoW.argtypes = [HMONITOR, ctypes.POINTER(MONITORINFO)]
    user32.GetMonitorInfoW.restype = BOOL

    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    user32.GetLastInputInfo.restype = BOOL

    user32.SetWinEventHook.argtypes = [
        DWORD,
        DWORD,
        HMODULE,
        WINEVENTPROC,
        DWORD,
        DWORD,
        DWORD,
    ]
    user32.SetWinEventHook.restype = HWINEVENTHOOK

    user32.UnhookWinEvent.argtypes = [HWINEVENTHOOK]
    user32.UnhookWinEvent.restype = BOOL

    user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), HWND, UINT, UINT, UINT]
    user32.PeekMessageW.restype = BOOL

    user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), HWND, UINT, UINT]
    user32.GetMessageW.restype = BOOL

    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.TranslateMessage.restype = BOOL

    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = LONG_PTR

    user32.PostThreadMessageW.argtypes = [DWORD, UINT, wt.WPARAM, wt.LPARAM]
    user32.PostThreadMessageW.restype = BOOL

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = DWORD

    kernel32.GetTickCount.argtypes = []
    kernel32.GetTickCount.restype = DWORD

    kernel32.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
    kernel32.OpenProcess.restype = HANDLE

    kernel32.QueryFullProcessImageNameW.argtypes = [
        HANDLE,
        DWORD,
        wt.LPWSTR,
        ctypes.POINTER(DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = BOOL

    kernel32.CloseHandle.argtypes = [HANDLE]
    kernel32.CloseHandle.restype = BOOL

    kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]
    kernel32.GetSystemPowerStatus.restype = BOOL

    kernel32.GetSystemTimes.argtypes = [
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetSystemTimes.restype = BOOL

    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    kernel32.GlobalMemoryStatusEx.restype = BOOL

    shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(INT)]
    shell32.SHQueryUserNotificationState.restype = ctypes.c_long

    dwmapi.DwmGetWindowAttribute.argtypes = [HWND, DWORD, ctypes.c_void_p, DWORD]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    user32.EnumWindows.restype = BOOL

    user32.GetWindowDC.argtypes = [HWND]
    user32.GetWindowDC.restype = HANDLE

    user32.ReleaseDC.argtypes = [HWND, HANDLE]
    user32.ReleaseDC.restype = INT

    user32.PrintWindow.argtypes = [HWND, HANDLE, UINT]
    user32.PrintWindow.restype = BOOL

    gdi32.CreateCompatibleDC.argtypes = [HANDLE]
    gdi32.CreateCompatibleDC.restype = HANDLE

    gdi32.CreateCompatibleBitmap.argtypes = [HANDLE, INT, INT]
    gdi32.CreateCompatibleBitmap.restype = HANDLE

    gdi32.SelectObject.argtypes = [HANDLE, HANDLE]
    gdi32.SelectObject.restype = HANDLE

    gdi32.DeleteObject.argtypes = [HANDLE]
    gdi32.DeleteObject.restype = BOOL

    gdi32.DeleteDC.argtypes = [HANDLE]
    gdi32.DeleteDC.restype = BOOL

    gdi32.GetDIBits.argtypes = [HANDLE, HANDLE, UINT, UINT, ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), UINT]
    gdi32.GetDIBits.restype = INT

    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
else:  # pragma: no cover - non-Windows fallback
    user32 = kernel32 = shell32 = dwmapi = gdi32 = None
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = None


def enable_per_monitor_dpi_awareness() -> bool:
    """Enable Per-Monitor V2 DPI awareness so window/monitor rects share physical coords."""
    if sys.platform != "win32" or user32 is None:
        return False
    try:
        return bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except Exception:
        return False


def get_foreground_hwnd() -> int:
    if sys.platform != "win32" or user32 is None:
        return 0
    hwnd = user32.GetForegroundWindow()
    return int(hwnd) if hwnd else 0


def get_window_pid_and_tid(hwnd: int) -> tuple[int, int]:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return 0, 0
    pid = DWORD(0)
    tid = user32.GetWindowThreadProcessId(HWND(hwnd), ctypes.byref(pid))
    return int(pid.value), int(tid)


def get_process_basename(pid: int) -> str:
    if sys.platform != "win32" or kernel32 is None or pid <= 0:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, DWORD(pid))
    if not handle:
        return ""
    try:
        buf_len = DWORD(512)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def get_window_title(hwnd: int) -> str:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return ""
    length = user32.GetWindowTextLengthW(HWND(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    copied = user32.GetWindowTextW(HWND(hwnd), buf, length + 1)
    return buf.value[:copied] if copied > 0 else ""


def get_window_class_name(hwnd: int) -> str:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    copied = user32.GetClassNameW(HWND(hwnd), buf, 256)
    return buf.value[:copied] if copied > 0 else ""


def get_window_info(hwnd: int) -> WindowInfo | None:
    if not hwnd:
        return None
    pid, tid = get_window_pid_and_tid(hwnd)
    if pid == 0 and tid == 0:
        return None
    return WindowInfo(
        hwnd=int(hwnd),
        pid=pid,
        tid=tid,
        process=get_process_basename(pid),
        title=get_window_title(hwnd),
        class_name=get_window_class_name(hwnd),
    )


def get_window_rect(hwnd: int) -> Rect | None:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return None
    rect = RECT()
    if not user32.GetWindowRect(HWND(hwnd), ctypes.byref(rect)):
        return None
    return Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def get_extended_frame_bounds(hwnd: int) -> Rect | None:
    """Return exact visible DWM frame bounds (DWMWA_EXTENDED_FRAME_BOUNDS), with GetWindowRect fallback."""
    if sys.platform != "win32" or not hwnd:
        return None
    if dwmapi is not None:
        rect = RECT()
        hr = dwmapi.DwmGetWindowAttribute(
            HWND(hwnd),
            DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect),
            ctypes.sizeof(RECT),
        )
        if hr == 0:
            return Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    return get_window_rect(hwnd)


def get_monitor_info_for_window(hwnd: int) -> tuple[Rect, Rect, bool] | None:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return None
    hmon = user32.MonitorFromWindow(HWND(hwnd), MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return None
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    rc_mon = Rect(
        int(mi.rcMonitor.left),
        int(mi.rcMonitor.top),
        int(mi.rcMonitor.right),
        int(mi.rcMonitor.bottom),
    )
    rc_work = Rect(
        int(mi.rcWork.left),
        int(mi.rcWork.top),
        int(mi.rcWork.right),
        int(mi.rcWork.bottom),
    )
    is_primary = bool(mi.dwFlags & MONITORINFOF_PRIMARY)
    return rc_mon, rc_work, is_primary


def is_window_visible_uncloaked(hwnd: int) -> bool:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return False
    h = HWND(hwnd)
    if not user32.IsWindowVisible(h) or user32.IsIconic(h):
        return False
    cloaked = DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(h, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    if hr == 0 and cloaked.value != 0:
        return False
    return True


def is_window_maximized_with_chrome(hwnd: int) -> bool:
    if sys.platform != "win32" or user32 is None or not hwnd:
        return False
    h = HWND(hwnd)
    if not user32.IsZoomed(h):
        return False
    style = int(user32.GetWindowLongW(h, GWL_STYLE))
    has_caption = (style & WS_CAPTION) == WS_CAPTION
    has_frame = (style & WS_THICKFRAME) == WS_THICKFRAME
    return has_caption and has_frame


def is_shell_or_desktop_window(hwnd: int, class_name: str) -> bool:
    if not hwnd:
        return True
    if sys.platform == "win32" and user32 is not None:
        desktop = user32.GetDesktopWindow()
        shell = user32.GetShellWindow()
        if (desktop and int(desktop) == hwnd) or (shell and int(shell) == hwnd):
            return True
    return class_name in SHELL_WINDOW_CLASSES


def query_user_notification_state() -> int:
    if sys.platform != "win32" or shell32 is None:
        return QUNS_ACCEPTS_NOTIFICATIONS
    state = INT(0)
    hr = shell32.SHQueryUserNotificationState(ctypes.byref(state))
    if hr != 0:
        return QUNS_ACCEPTS_NOTIFICATIONS
    return int(state.value)


def get_idle_seconds() -> float:
    if sys.platform != "win32" or user32 is None or kernel32 is None:
        return 0.0
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    now_ms = int(kernel32.GetTickCount())
    elapsed_ms = (now_ms - int(lii.dwTime)) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def get_system_power_status() -> PowerStatus | None:
    """Query Win32 GetSystemPowerStatus without importing psutil."""
    if sys.platform != "win32" or kernel32 is None:
        return None
    sps = SYSTEM_POWER_STATUS()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
        return None
    has_battery = not bool(sps.BatteryFlag & 128) and sps.BatteryLifePercent != 255
    ac_online = True if sps.ACLineStatus == 1 else (False if sps.ACLineStatus == 0 else None)
    battery_percent = int(sps.BatteryLifePercent) if 0 <= sps.BatteryLifePercent <= 100 else None
    charging = bool(sps.BatteryFlag & 8)
    return PowerStatus(
        ac_online=ac_online,
        battery_percent=battery_percent,
        has_battery=has_battery,
        charging=charging,
    )


def _filetime_to_int(ft: FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def get_system_cpu_times() -> SystemCpuTimes | None:
    """Query Win32 GetSystemTimes counters in 100ns ticks."""
    if sys.platform != "win32" or kernel32 is None:
        return None
    idle_ft = FILETIME()
    kernel_ft = FILETIME()
    user_ft = FILETIME()
    if not kernel32.GetSystemTimes(
        ctypes.byref(idle_ft),
        ctypes.byref(kernel_ft),
        ctypes.byref(user_ft),
    ):
        return None
    return SystemCpuTimes(
        idle=_filetime_to_int(idle_ft),
        kernel=_filetime_to_int(kernel_ft),
        user=_filetime_to_int(user_ft),
    )


def compute_cpu_percent(prev: SystemCpuTimes, curr: SystemCpuTimes) -> float:
    """Compute system-wide CPU % between two GetSystemTimes snapshots (kernel includes idle)."""
    total = (curr.kernel - prev.kernel) + (curr.user - prev.user)
    if total <= 0:
        return 0.0
    idle_delta = max(0, curr.idle - prev.idle)
    busy = max(0, total - idle_delta)
    return max(0.0, min(100.0, (busy / total) * 100.0))


def get_system_memory_status() -> MemoryStatus | None:
    """Query Win32 GlobalMemoryStatusEx without importing psutil."""
    if sys.platform != "win32" or kernel32 is None:
        return None
    ms = MEMORYSTATUSEX()
    ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
        return None
    return MemoryStatus(
        percent_used=float(ms.dwMemoryLoad),
        total_mb=ms.ullTotalPhys / (1024.0 * 1024.0),
        avail_mb=ms.ullAvailPhys / (1024.0 * 1024.0),
    )


def apply_overlay_ex_styles(hwnd: int, *, click_through_full: bool) -> bool:
    """Apply WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW and toggle WS_EX_TRANSPARENT in-place."""
    if sys.platform != "win32" or user32 is None or not hwnd:
        return False
    h = HWND(hwnd)
    ex_style = int(user32.GetWindowLongPtrW(h, GWL_EXSTYLE))
    new_style = ex_style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    if click_through_full:
        new_style |= WS_EX_TRANSPARENT
    else:
        new_style &= ~WS_EX_TRANSPARENT
    user32.SetWindowLongPtrW(h, GWL_EXSTYLE, LONG_PTR(new_style))
    return bool(
        user32.SetWindowPos(
            h,
            None,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    )


def enumerate_visible_windows(
    *,
    own_pid: int = 0,
    ignore_titles: Sequence[str] | frozenset[str] = (),
) -> list[dict[str, object]]:
    """Enumerate top-level visible uncloaked windows with physical bounds."""
    if sys.platform != "win32" or user32 is None:
        return []
    ignored = set(ignore_titles)
    found: list[dict[str, object]] = []

    def _cb(hwnd_ptr: int, _lparam: int) -> bool:
        hwnd = int(hwnd_ptr) if hwnd_ptr else 0
        if not hwnd or not is_window_visible_uncloaked(hwnd):
            return True
        info = get_window_info(hwnd)
        if info is None or not info.title.strip():
            return True
        if own_pid and info.pid == own_pid:
            return True
        if info.title in ignored or is_shell_or_desktop_window(hwnd, info.class_name):
            return True
        rect = get_extended_frame_bounds(hwnd)
        if rect is None or (rect.right - rect.left) < 32 or (rect.bottom - rect.top) < 32:
            return True
        found.append(
            {
                "hwnd": info.hwnd,
                "pid": info.pid,
                "tid": info.tid,
                "process": info.process,
                "title": info.title,
                "class_name": info.class_name,
                "rect_phys": [rect.left, rect.top, rect.right, rect.bottom],
                "is_maximized": is_window_maximized_with_chrome(hwnd),
            }
        )
        return True

    proc = WNDENUMPROC(_cb)
    user32.EnumWindows(proc, 0)
    return found


def capture_window_bgra_printwindow(hwnd: int) -> tuple[bytes, int, int, Rect] | None:
    """Capture an occlusion-free BGRA frame of a window via Win32 PrintWindow (PW_RENDERFULLCONTENT)."""
    if sys.platform != "win32" or user32 is None or gdi32 is None or not hwnd:
        return None
    if not is_window_visible_uncloaked(hwnd):
        return None
    win_rect = get_window_rect(hwnd)
    ext_rect = get_extended_frame_bounds(hwnd) or win_rect
    if win_rect is None or ext_rect is None:
        return None
    w = int(win_rect.right - win_rect.left)
    h = int(win_rect.bottom - win_rect.top)
    if w < 32 or h < 32 or w > 16384 or h > 16384:
        return None

    h_wnd = HWND(hwnd)
    wnd_dc = user32.GetWindowDC(h_wnd)
    if not wnd_dc:
        return None
    mem_dc = None
    bmp = None
    old_obj = None
    try:
        mem_dc = gdi32.CreateCompatibleDC(wnd_dc)
        if not mem_dc:
            return None
        bmp = gdi32.CreateCompatibleBitmap(wnd_dc, w, h)
        if not bmp:
            return None
        old_obj = gdi32.SelectObject(mem_dc, bmp)
        # PW_RENDERFULLCONTENT = 0x00000002 renders DirectComposition / modern DWM surfaces
        ok = bool(user32.PrintWindow(h_wnd, mem_dc, 2))
        if not ok:
            ok = bool(user32.PrintWindow(h_wnd, mem_dc, 0))
        if not ok:
            return None

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf_size = w * h * 4
        buf = ctypes.create_string_buffer(buf_size)
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            return None

        raw = buf.raw
        # Guard against all-black failed D3D/hardware-protected PrintWindow buffers
        sample_step = max(4, (buf_size // 512) & ~3)
        non_zero = False
        for offset in range(0, min(buf_size, sample_step * 512), sample_step):
            if raw[offset] or raw[offset + 1] or raw[offset + 2]:
                non_zero = True
                break
        if not non_zero:
            return None

        # Crop invisible DWM shadow border if extended frame bounds are tighter than GetWindowRect
        crop_l = max(0, min(w - 1, ext_rect.left - win_rect.left))
        crop_t = max(0, min(h - 1, ext_rect.top - win_rect.top))
        crop_r = max(crop_l + 1, min(w, w - (win_rect.right - ext_rect.right)))
        crop_b = max(crop_t + 1, min(h, h - (win_rect.bottom - ext_rect.bottom)))
        if (crop_l, crop_t, crop_r, crop_b) == (0, 0, w, h):
            return raw, w, h, win_rect

        cw = crop_r - crop_l
        ch = crop_b - crop_t
        if cw < 32 or ch < 32:
            return raw, w, h, win_rect
        stride = w * 4
        row_bytes = cw * 4
        cropped = bytearray(cw * ch * 4)
        for row_idx in range(ch):
            src_off = (crop_t + row_idx) * stride + crop_l * 4
            dst_off = row_idx * row_bytes
            cropped[dst_off : dst_off + row_bytes] = raw[src_off : src_off + row_bytes]
        cropped_rect = Rect(
            win_rect.left + crop_l,
            win_rect.top + crop_t,
            win_rect.left + crop_r,
            win_rect.top + crop_b,
        )
        return bytes(cropped), cw, ch, cropped_rect
    finally:
        if mem_dc and old_obj:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(h_wnd, wnd_dc)


WinEventCallback = Callable[[int, int, int, int, int, int], None]


class WinEventHookThread:
    """Dedicated OS thread with blocking GetMessageW pump for SetWinEventHook callbacks."""

    def __init__(
        self,
        events: Sequence[int],
        callback: WinEventCallback,
        *,
        location_callback: WinEventCallback | None = None,
        namechange_callback: WinEventCallback | None = None,
        name: str = "win32-event-hook",
    ) -> None:
        self._events = tuple(events)
        self._callback = callback
        self._location_callback = location_callback
        self._namechange_callback = namechange_callback
        self._name = name
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._start_error: BaseException | None = None
        self._proc: object | None = None
        self._loc_proc: object | None = None
        self._name_proc: object | None = None
        self._hooks: list[int] = []
        self._location_hook: int = 0
        self._location_tid: int = 0
        self._namechange_hook: int = 0
        self._namechange_tid: int = 0
        self._stopping = False

    def start(self, timeout: float = 3.0) -> None:
        if sys.platform != "win32":
            raise RuntimeError("WinEventHookThread is only supported on Windows")
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            raise TimeoutError(f"Timed out starting {self._name}")
        if self._start_error is not None:
            raise RuntimeError(f"Failed starting {self._name}: {self._start_error}") from self._start_error

    def set_location_hook_thread(self, tid: int) -> None:
        """Dynamically scope EVENT_OBJECT_LOCATIONCHANGE to a specific foreground tid (or 0 to unhook)."""
        if sys.platform != "win32" or user32 is None:
            return
        if self._stopping or self._tid == 0 or self._location_callback is None:
            return
        user32.PostThreadMessageW(
            DWORD(self._tid),
            UINT(WM_APP_SET_LOCATION_THREAD),
            wt.WPARAM(int(tid)),
            wt.LPARAM(0),
        )

    def set_namechange_hook_thread(self, tid: int) -> None:
        """Dynamically scope EVENT_OBJECT_NAMECHANGE to a specific foreground tid (or 0 to unhook)."""
        if sys.platform != "win32" or user32 is None:
            return
        if self._stopping or self._tid == 0 or self._namechange_callback is None:
            return
        user32.PostThreadMessageW(
            DWORD(self._tid),
            UINT(WM_APP_SET_NAMECHANGE_THREAD),
            wt.WPARAM(int(tid)),
            wt.LPARAM(0),
        )

    def stop(self, timeout: float = 2.0) -> None:
        self._stopping = True
        if sys.platform == "win32" and user32 is not None and self._tid:
            user32.PostThreadMessageW(DWORD(self._tid), UINT(WM_QUIT), wt.WPARAM(0), wt.LPARAM(0))
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        self._tid = 0

    def _apply_location_thread_on_hook_thread(self, target_tid: int) -> None:
        if target_tid == self._location_tid:
            return
        if self._location_hook:
            user32.UnhookWinEvent(HWINEVENTHOOK(self._location_hook))
            self._location_hook = 0
        self._location_tid = 0
        if target_tid > 0 and self._loc_proc is not None:
            hook = user32.SetWinEventHook(
                DWORD(EVENT_OBJECT_LOCATIONCHANGE),
                DWORD(EVENT_OBJECT_LOCATIONCHANGE),
                None,
                self._loc_proc,
                DWORD(0),
                DWORD(target_tid),
                DWORD(WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS),
            )
            if hook:
                self._location_hook = int(hook)
                self._location_tid = target_tid

    def _apply_namechange_thread_on_hook_thread(self, target_tid: int) -> None:
        if target_tid == self._namechange_tid:
            return
        if self._namechange_hook:
            user32.UnhookWinEvent(HWINEVENTHOOK(self._namechange_hook))
            self._namechange_hook = 0
        self._namechange_tid = 0
        if target_tid > 0 and self._name_proc is not None:
            hook = user32.SetWinEventHook(
                DWORD(EVENT_OBJECT_NAMECHANGE),
                DWORD(EVENT_OBJECT_NAMECHANGE),
                None,
                self._name_proc,
                DWORD(0),
                DWORD(target_tid),
                DWORD(WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS),
            )
            if hook:
                self._namechange_hook = int(hook)
                self._namechange_tid = target_tid

    def _run(self) -> None:
        msg = wt.MSG()
        try:
            # Force creation of this thread's message queue before signaling ready.
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
            self._tid = int(kernel32.GetCurrentThreadId())

            def _trampoline(_hook: int, event: int, hwnd: int, id_obj: int, id_child: int, tid: int, ev_time: int) -> None:
                try:
                    self._callback(
                        int(event),
                        int(hwnd) if hwnd else 0,
                        int(id_obj),
                        int(id_child),
                        int(tid),
                        int(ev_time),
                    )
                except Exception:
                    logger.exception("Unhandled exception inside WinEvent callback (%s)", self._name)

            self._proc = WINEVENTPROC(_trampoline)

            if self._location_callback is not None:
                def _loc_trampoline(_hook: int, event: int, hwnd: int, id_obj: int, id_child: int, tid: int, ev_time: int) -> None:
                    try:
                        self._location_callback(
                            int(event),
                            int(hwnd) if hwnd else 0,
                            int(id_obj),
                            int(id_child),
                            int(tid),
                            int(ev_time),
                        )
                    except Exception:
                        logger.exception("Unhandled exception inside WinEvent location callback (%s)", self._name)

                self._loc_proc = WINEVENTPROC(_loc_trampoline)

            if self._namechange_callback is not None:
                def _name_trampoline(_hook: int, event: int, hwnd: int, id_obj: int, id_child: int, tid: int, ev_time: int) -> None:
                    try:
                        self._namechange_callback(
                            int(event),
                            int(hwnd) if hwnd else 0,
                            int(id_obj),
                            int(id_child),
                            int(tid),
                            int(ev_time),
                        )
                    except Exception:
                        logger.exception("Unhandled exception inside WinEvent namechange callback (%s)", self._name)

                self._name_proc = WINEVENTPROC(_name_trampoline)

            for ev in self._events:
                hook = user32.SetWinEventHook(
                    DWORD(ev),
                    DWORD(ev),
                    None,
                    self._proc,
                    DWORD(0),
                    DWORD(0),
                    DWORD(WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS),
                )
                if not hook:
                    err = ctypes.get_last_error()
                    raise OSError(err, f"SetWinEventHook failed for event 0x{ev:04X}")
                self._hooks.append(int(hook))
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            self._cleanup_hooks()
            return

        self._ready.set()

        try:
            while True:
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                if not msg.hWnd and msg.message == WM_APP_SET_LOCATION_THREAD:
                    self._apply_location_thread_on_hook_thread(int(msg.wParam))
                    continue
                if not msg.hWnd and msg.message == WM_APP_SET_NAMECHANGE_THREAD:
                    self._apply_namechange_thread_on_hook_thread(int(msg.wParam))
                    continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._cleanup_hooks()

    def _cleanup_hooks(self) -> None:
        if sys.platform != "win32" or user32 is None:
            return
        for hook in self._hooks:
            try:
                user32.UnhookWinEvent(HWINEVENTHOOK(hook))
            except Exception:
                pass
        self._hooks.clear()
        if self._location_hook:
            try:
                user32.UnhookWinEvent(HWINEVENTHOOK(self._location_hook))
            except Exception:
                pass
            self._location_hook = 0
        self._location_tid = 0
        if self._namechange_hook:
            try:
                user32.UnhookWinEvent(HWINEVENTHOOK(self._namechange_hook))
            except Exception:
                pass
            self._namechange_hook = 0
        self._namechange_tid = 0
        self._proc = None
        self._loc_proc = None
        self._name_proc = None
