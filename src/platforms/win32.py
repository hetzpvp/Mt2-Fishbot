"""
Windows primitives (Win32 API). See platforms/__init__.py for the contract.

The code here was moved unchanged out of window_manager.py and
screen_capture.py; the policy around it (retries, caching, verification)
lives in those shared modules.
"""

import ctypes
import threading
import sys
from ctypes import wintypes
from typing import List, Optional, Tuple

import numpy as np

try:
    import pygetwindow as gw
except Exception:  # not installed (tests / tooling)
    gw = None

# Private library handles: ctypes.windll.user32 is one shared object, so
# setting argtypes on it would change the prototypes that pygetwindow,
# pyautogui and pynput call through as well.
try:
    _user32 = ctypes.WinDLL("user32")
    _kernel32 = ctypes.WinDLL("kernel32")
    _gdi32 = ctypes.WinDLL("gdi32")
except (AttributeError, OSError):  # non-Windows (tests / tooling)
    _user32 = None
    _kernel32 = None
    _gdi32 = None
_SW_RESTORE = 9
_PW_RENDERFULLCONTENT = 0x2
_DIB_RGB_COLORS = 0
_BI_RGB = 0


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


if _user32 is not None:
    # Explicit prototypes: HWND is pointer-sized, so the default c_int
    # conversion is only safe by accident on 64-bit Python.
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _user32.GetDC.restype = wintypes.HDC
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.PrintWindow.restype = wintypes.BOOL
    _user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]

    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    _gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _gdi32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ]
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    _gdi32.BitBlt.restype = wintypes.BOOL
    _gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    _gdi32.GdiFlush.restype = wintypes.BOOL


# ------------------------------------------------------------------ windows

def available() -> bool:
    return _user32 is not None


def list_windows() -> List[object]:
    """All top-level windows as pygetwindow objects (unfiltered)."""
    if gw is None:
        return []
    # getAllWindows() directly - more reliable on Windows 10 than iterating processes
    return list(gw.getAllWindows())


def is_window(hwnd) -> bool:
    return bool(hwnd) and _user32 is not None and bool(_user32.IsWindow(hwnd))


def get_foreground():
    if _user32 is None:
        return 0
    return _user32.GetForegroundWindow() or 0


def set_foreground(hwnd) -> None:
    _user32.SetForegroundWindow(hwnd)


def force_foreground(hwnd) -> None:
    """SetForegroundWindow with the AttachThreadInput workaround.

    Windows refuses SetForegroundWindow from a process that doesn't own
    the foreground. Attaching to the current foreground thread's input
    queue lifts that restriction for the duration of the call."""
    fg = _user32.GetForegroundWindow()
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(cur_tid, fg_tid, False)


def is_minimized(hwnd) -> bool:
    return bool(_user32.IsIconic(hwnd))


def restore(hwnd) -> None:
    _user32.ShowWindow(hwnd, _SW_RESTORE)


def get_client_rect(hwnd) -> Optional[Tuple[int, int, int, int]]:
    """Client area in screen coordinates (diagnostics only: the bot itself
    works in GetWindowRect coordinates)."""
    if not hwnd or _user32 is None:
        return None
    r = wintypes.RECT()
    if not _user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(r)):
        return None
    pt = wintypes.POINT(0, 0)
    _user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(pt))
    return (pt.x, pt.y, r.right - r.left, r.bottom - r.top)


def monitor_of(hwnd) -> Optional[str]:
    """The monitor the window is (mostly) on, with its rect and DPI
    (diagnostics only)."""
    if not hwnd or _user32 is None:
        return None
    try:
        class _MI(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                        ("szDevice", wintypes.WCHAR * 32)]
        _user32.MonitorFromWindow.restype = wintypes.HMONITOR
        _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        hmon = _user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        info = _MI()
        info.cbSize = ctypes.sizeof(_MI)
        _user32.GetMonitorInfoW(hmon, ctypes.byref(info))
        r = info.rcMonitor
        dpi = ""
        try:
            dx, dy = ctypes.c_uint(0), ctypes.c_uint(0)
            ctypes.WinDLL("shcore").GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy))
            dpi = f" dpi={dx.value} scale={dx.value / 96 * 100:.0f}%"
        except Exception:
            pass
        try:
            dpi += f" window_dpi={_user32.GetDpiForWindow(wintypes.HWND(hwnd))}"
        except Exception:
            pass
        return (f"{info.szDevice} ({r.left},{r.top})-({r.right},{r.bottom}) "
                f"{r.right - r.left}x{r.bottom - r.top} primary={bool(info.dwFlags & 1)}{dpi}")
    except Exception as e:
        return f"unknown ({e})"


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _DCHeader(ctypes.Structure):          # DISPLAYCONFIG_DEVICE_INFO_HEADER
    _fields_ = [("type", ctypes.c_uint32), ("size", ctypes.c_uint32),
                ("adapterId", _LUID), ("id", ctypes.c_uint32)]


class _DCPathSource(ctypes.Structure):      # DISPLAYCONFIG_PATH_SOURCE_INFO
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32),
                ("modeInfoIdx", ctypes.c_uint32), ("statusFlags", ctypes.c_uint32)]


class _DCPathTarget(ctypes.Structure):      # DISPLAYCONFIG_PATH_TARGET_INFO
    _fields_ = [("adapterId", _LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_uint32), ("rotation", ctypes.c_uint32),
                ("scaling", ctypes.c_uint32), ("refreshNum", ctypes.c_uint32), ("refreshDen", ctypes.c_uint32),
                ("scanLineOrdering", ctypes.c_uint32), ("targetAvailable", wintypes.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class _DCPath(ctypes.Structure):            # DISPLAYCONFIG_PATH_INFO (72 bytes)
    _fields_ = [("sourceInfo", _DCPathSource), ("targetInfo", _DCPathTarget), ("flags", ctypes.c_uint32)]


class _DCMode(ctypes.Structure):            # DISPLAYCONFIG_MODE_INFO (64 bytes)
    _fields_ = [("infoType", ctypes.c_uint32), ("id", ctypes.c_uint32), ("adapterId", _LUID),
                ("info", ctypes.c_uint64 * 6)]


class _DCSourceName(ctypes.Structure):      # DISPLAYCONFIG_SOURCE_DEVICE_NAME
    _fields_ = [("header", _DCHeader), ("viewGdiDeviceName", wintypes.WCHAR * 32)]


class _DCAdvancedColor(ctypes.Structure):   # DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO
    _fields_ = [("header", _DCHeader), ("value", ctypes.c_uint32),
                ("colorEncoding", ctypes.c_uint32), ("bitsPerColorChannel", ctypes.c_uint32)]


class _DCSdrWhite(ctypes.Structure):        # DISPLAYCONFIG_SDR_WHITE_LEVEL
    _fields_ = [("header", _DCHeader), ("SDRWhiteLevel", ctypes.c_ulong)]


_QDC_ONLY_ACTIVE_PATHS = 2
_DC_GET_SOURCE_NAME = 1
_DC_GET_ADVANCED_COLOR_INFO = 9
_DC_GET_SDR_WHITE_LEVEL = 11


def display_color(hwnd) -> Optional[dict]:
    """Windows HDR on the monitor the window is (mostly) on:
    ``{"device", "hdr", "sdr_white_nits"}``, or None when it cannot be
    read (an older Windows, Wine, no such monitor).

    With HDR on, a desktop copy (BitBlt of the screen, which mss does) of an
    SDR game comes out too bright (bitblt-hdr exists to fix exactly that for
    screenshot tools); how much follows the "SDR content brightness" slider,
    the SDR white level here (80 nits = SDR as is)."""
    if not hwnd or _user32 is None:
        return None
    try:
        class _MI(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                        ("szDevice", wintypes.WCHAR * 32)]
        _user32.MonitorFromWindow.restype = wintypes.HMONITOR
        _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        info = _MI()
        info.cbSize = ctypes.sizeof(_MI)
        if not _user32.GetMonitorInfoW(_user32.MonitorFromWindow(hwnd, 2), ctypes.byref(info)):
            return None
        device = info.szDevice
        n_paths, n_modes = ctypes.c_uint32(0), ctypes.c_uint32(0)
        if _user32.GetDisplayConfigBufferSizes(_QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths),
                                               ctypes.byref(n_modes)) != 0:
            return None
        paths = (_DCPath * max(1, n_paths.value))()
        modes = (_DCMode * max(1, n_modes.value))()
        if _user32.QueryDisplayConfig(_QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths,
                                      ctypes.byref(n_modes), modes, None) != 0:
            return None
        get_info = _user32.DisplayConfigGetDeviceInfo
        for path in paths[:n_paths.value]:
            name = _DCSourceName()
            name.header.type, name.header.size = _DC_GET_SOURCE_NAME, ctypes.sizeof(_DCSourceName)
            name.header.adapterId, name.header.id = path.sourceInfo.adapterId, path.sourceInfo.id
            if get_info(ctypes.byref(name)) != 0 or name.viewGdiDeviceName != device:
                continue
            color = _DCAdvancedColor()
            color.header.type, color.header.size = _DC_GET_ADVANCED_COLOR_INFO, ctypes.sizeof(_DCAdvancedColor)
            color.header.adapterId, color.header.id = path.targetInfo.adapterId, path.targetInfo.id
            if get_info(ctypes.byref(color)) != 0:
                return None
            # bit 1 advancedColorEnabled, bit 2 wideColorEnforced (colour
            # management on an SDR panel: not HDR)
            hdr = bool(color.value & 0x2) and not color.value & 0x4
            white = _DCSdrWhite()
            white.header.type, white.header.size = _DC_GET_SDR_WHITE_LEVEL, ctypes.sizeof(_DCSdrWhite)
            white.header.adapterId, white.header.id = path.targetInfo.adapterId, path.targetInfo.id
            nits = white.SDRWhiteLevel * 80.0 / 1000.0 if get_info(ctypes.byref(white)) == 0 else None
            return {"device": device, "hdr": hdr, "sdr_white_nits": nits}
        return None
    except Exception:
        return None


def get_window_rect(hwnd) -> Optional[Tuple[int, int, int, int]]:
    """One GetWindowRect syscall (pygetwindow issues one per attribute)."""
    if not hwnd or _user32 is None:
        return None
    r = wintypes.RECT()
    if _user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)
    return None


# Shell windows that are "foreground" when the desktop or taskbar was
# clicked, but lie under (or beside) every normal window.
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_MIN_COVER_PX = 16   # overlap that counts (window rects include invisible resize borders)


def foreground_cover(hwnd, ignore=()) -> Optional[str]:
    """Optional platform function (screen_capture.py): the title of the
    foreground window when it is another program's window lying over
    ``hwnd`` — a screen copy of ``hwnd`` then shows that window. None when
    the game itself (or one of ``ignore``, or the shell) is in front, or the
    foreground window does not overlap it."""
    if not hwnd or _user32 is None:
        return None
    fg = get_foreground()
    if not fg or fg == hwnd or fg in ignore:
        return None
    try:
        if not _user32.IsWindowVisible(fg) or _user32.IsIconic(fg):
            return None
        cls = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(fg, cls, 256)
        if cls.value in _SHELL_CLASSES:
            return None
        pid_game, pid_fg = wintypes.DWORD(), wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_game))
        _user32.GetWindowThreadProcessId(fg, ctypes.byref(pid_fg))
        if pid_game.value and pid_game.value == pid_fg.value:
            return None   # the game's own pop-up
        a, b = get_window_rect(hwnd), get_window_rect(fg)
        if not a or not b:
            return None
        w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
        h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
        if w < _MIN_COVER_PX or h < _MIN_COVER_PX:
            return None
        title = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(fg, title, 256)
        return title.value or cls.value or "another window"
    except Exception:
        return None


# ------------------------------------------------------------------ capture

def screen_capture_reliable() -> bool:
    """A desktop copy (mss) shows whatever is on top, which is the game while
    its window is in front (screen_capture.py decides when that is)."""
    return True


def render_window(hwnd, width: int, height: int) -> Optional[np.ndarray]:
    """Renders ``hwnd`` into a (height, width, 4) BGRA array, or None on failure
    (``PrintWindow`` + ``PW_RENDERFULLCONTENT``)."""
    if _user32 is None or width <= 0 or height <= 0:
        return None
    hdc_screen = _user32.GetDC(None)
    if not hdc_screen:
        return None
    hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = _gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
    old = _gdi32.SelectObject(hdc_mem, hbmp) if (hdc_mem and hbmp) else None
    try:
        if not hdc_mem or not hbmp:
            return None
        if not _user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT):
            return None

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # negative => top-down rows
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB

        # Pixels go straight into numpy-owned memory (no intermediate copy).
        out = np.empty((height, width, 4), dtype=np.uint8)
        # The bitmap must not be selected into a DC while GetDIBits reads it.
        _gdi32.SelectObject(hdc_mem, old)
        old = None
        rows = _gdi32.GetDIBits(hdc_mem, hbmp, 0, height,
                                out.ctypes.data_as(ctypes.c_void_p),
                                ctypes.byref(bmi), _DIB_RGB_COLORS)
        return out if rows == height else None
    finally:
        if old is not None:
            _gdi32.SelectObject(hdc_mem, old)
        if hbmp:
            _gdi32.DeleteObject(hbmp)
        if hdc_mem:
            _gdi32.DeleteDC(hdc_mem)
        _user32.ReleaseDC(None, hdc_screen)


_SRCCOPY = 0x00CC0020
_area_tls = threading.local()


class _AreaRenderer:
    """GDI objects one thread keeps for render_window_area: a memory DC with
    a bitmap of the window's size that PrintWindow draws into, and a small
    DIB section per crop size the asked rectangle is copied to. Made once
    instead of per frame (a DC, a window-sized bitmap and a window-sized
    numpy array per crop, ~125 times a second per bot in the minigame)."""

    def __init__(self):
        self.size = None           # (w, h) of the window bitmap
        self.hdc_screen = None
        self.hdc_mem = None
        self.hbmp = None
        self.old = None
        self.crops = {}            # (w, h) -> (hdc, hbitmap, old, bits pointer)

    def window_dc(self, width: int, height: int):
        if self.size == (width, height) and self.hdc_mem:
            return self.hdc_mem
        self.close()
        self.hdc_screen = _user32.GetDC(None)
        if not self.hdc_screen:
            return None
        self.hdc_mem = _gdi32.CreateCompatibleDC(self.hdc_screen)
        self.hbmp = _gdi32.CreateCompatibleBitmap(self.hdc_screen, width, height)
        if not self.hdc_mem or not self.hbmp:
            self.close()
            return None
        self.old = _gdi32.SelectObject(self.hdc_mem, self.hbmp)
        self.size = (width, height)
        return self.hdc_mem

    def crop(self, width: int, height: int):
        got = self.crops.get((width, height))
        if got is not None:
            return got
        if len(self.crops) >= 8:          # the bots ask for a handful of sizes
            self._close_crops()
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down rows
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits = ctypes.c_void_p()
        hdc = _gdi32.CreateCompatibleDC(self.hdc_screen)
        hsec = _gdi32.CreateDIBSection(self.hdc_screen, ctypes.byref(bmi), _DIB_RGB_COLORS,
                                       ctypes.byref(bits), None, 0) if hdc else None
        if not hdc or not hsec or not bits.value:
            if hsec:
                _gdi32.DeleteObject(hsec)
            if hdc:
                _gdi32.DeleteDC(hdc)
            return None
        old = _gdi32.SelectObject(hdc, hsec)
        got = self.crops[(width, height)] = (hdc, hsec, old, bits.value)
        return got

    def _close_crops(self):
        for hdc, hsec, old, _ in self.crops.values():
            _gdi32.SelectObject(hdc, old)
            _gdi32.DeleteObject(hsec)
            _gdi32.DeleteDC(hdc)
        self.crops = {}

    def close(self):
        self._close_crops()
        if self.hdc_mem:
            if self.old:
                _gdi32.SelectObject(self.hdc_mem, self.old)
            _gdi32.DeleteDC(self.hdc_mem)
        if self.hbmp:
            _gdi32.DeleteObject(self.hbmp)
        if self.hdc_screen:
            _user32.ReleaseDC(None, self.hdc_screen)
        self.size = self.hdc_screen = self.hdc_mem = self.hbmp = self.old = None


def render_window_area(hwnd, x: int, y: int, width: int, height: int) -> Optional[np.ndarray]:
    """Optional platform function (screen_capture.py): only the rectangle
    (x, y, width, height) of the window's own render, as a (height, width,
    4) BGRA array; the part outside the window is black. None when none of
    it lies inside the window, or on failure.

    PrintWindow still renders the whole window (a D3D game has nothing
    smaller to give), but into GDI objects kept per thread, and only the
    rectangle asked for is copied out: render_window made a DC, a bitmap and
    a numpy array of the whole window for every crop."""
    if _user32 is None or not hwnd or width <= 0 or height <= 0:
        return None
    rect = get_window_rect(hwnd)
    if rect is None:
        return None
    win_w, win_h = rect[2], rect[3]
    x1, y1 = max(0, int(x)), max(0, int(y))
    x2, y2 = min(win_w, int(x) + width), min(win_h, int(y) + height)
    if x2 <= x1 or y2 <= y1:
        return None
    r = getattr(_area_tls, "renderer", None)
    if r is None:
        r = _area_tls.renderer = _AreaRenderer()
    hdc_mem = r.window_dc(win_w, win_h)
    if hdc_mem is None or not _user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT):
        return None
    cw, ch = x2 - x1, y2 - y1
    crop = r.crop(cw, ch)
    if crop is None:
        return None
    hdc, _, _, bits = crop
    if not _gdi32.BitBlt(hdc, 0, 0, cw, ch, hdc_mem, x1, y1, _SRCCOPY):
        return None
    _gdi32.GdiFlush()
    part = np.ctypeslib.as_array((ctypes.c_uint8 * (cw * ch * 4)).from_address(bits)).reshape(ch, cw, 4)
    if (cw, ch) == (width, height):
        return part.copy()
    out = np.zeros((height, width, 4), dtype=np.uint8)
    out[y1 - int(y):y2 - int(y), x1 - int(x):x2 - int(x)] = part
    return out


# Diagnostic log: the requests that change the desktop are traced
# (set_foreground: the FOCUS lines of window_manager say what it did).
import diag  # noqa: E402

diag.trace_module(sys.modules[__name__], ("list_windows", "force_foreground", "restore"))


# ------------------------------------------------------------------ input reach
#
# OPTIONAL functions (see platforms/__init__.py): the bots call them through
# getattr, and other platforms simply don't have them.

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_ERROR_ACCESS_DENIED = 5
_HIGH_INTEGRITY = 0x3000
_GA_ROOT = 2
_VK_SHIFT, _VK_MENU = 0x10, 0x12

try:
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True) if _user32 is not None else None
except (AttributeError, OSError):
    _advapi32 = None

if _user32 is not None:
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _user32.WindowFromPoint.restype = wintypes.HWND
    _user32.WindowFromPoint.argtypes = [wintypes.POINT]
    _user32.GetAncestor.restype = wintypes.HWND
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
if _advapi32 is not None:
    _advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                              wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    _advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    _advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    _advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]


def _token_integrity(process) -> Optional[int]:
    """Integrity level RID of a process handle's token (0x2000 medium,
    0x3000 high = run as administrator). PermissionError when the token
    cannot be opened (a process running at a higher level than ours)."""
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
        if ctypes.get_last_error() == _ERROR_ACCESS_DENIED:
            raise PermissionError("token access denied")
        return None
    try:
        needed = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not _advapi32.GetTokenInformation(token, _TOKEN_INTEGRITY_LEVEL, buf, needed, ctypes.byref(needed)):
            return None
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]   # TOKEN_MANDATORY_LABEL.Label.Sid
        count = _advapi32.GetSidSubAuthorityCount(sid)[0]
        return int(_advapi32.GetSidSubAuthority(sid, count - 1)[0])
    finally:
        _kernel32.CloseHandle(token)


def input_blocked(hwnd) -> Optional[bool]:
    """Whether Windows drops our keys and clicks to ``hwnd`` (UIPI): the
    window's process runs at a higher integrity level than ours, i.e. the
    game (or the launcher that started it) runs as administrator and the
    bot does not. Windows then drops every injected key and click without
    an error, while the focus and the pictures still work. None: unknown."""
    if _user32 is None or _advapi32 is None or not hwnd:
        return None
    try:
        own = _token_integrity(_kernel32.GetCurrentProcess())
    except PermissionError:
        return None
    if own is None:
        return None
    if own >= _HIGH_INTEGRITY:
        return False                  # elevated ourselves: nothing on the desktop is above us
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    process = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not process:
        return True                   # not even its basic information: an elevated process
    try:
        try:
            other = _token_integrity(process)
        except PermissionError:
            return True               # its token is closed to a normal process: elevated
        return None if other is None else other > own
    finally:
        _kernel32.CloseHandle(process)


def window_at(x: int, y: int):
    """The top-level window under screen point (x, y), or None: the one a
    click there reaches (a notification or overlay drawn over the game
    takes it, though the game is the foreground window)."""
    if _user32 is None:
        return None
    hwnd = _user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return None
    return _user32.GetAncestor(hwnd, _GA_ROOT) or hwnd


def window_title(hwnd) -> str:
    if _user32 is None or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def modifiers_held() -> Optional[set]:
    """The modifier keys held on the real keyboard that the bot never presses
    itself: {'shift', 'alt'} (Ctrl is left out, the quick skip holds it)."""
    if _user32 is None:
        return None
    held = set()
    if _user32.GetAsyncKeyState(_VK_SHIFT) & 0x8000:
        held.add("shift")
    if _user32.GetAsyncKeyState(_VK_MENU) & 0x8000:
        held.add("alt")
    return held
