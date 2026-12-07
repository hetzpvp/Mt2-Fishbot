"""Checks and times platforms/win32.py's render_window_area against
render_window on a window this script opens and paints itself.

Run with a Windows Python (on Windows, or under Wine on a private display):

    xvfb-run -a env WINEPREFIX=~/.local/share/fishbot-winbuild/prefix WINEDEBUG=-all \\
        wine ~/.local/share/fishbot-winbuild/py/tools/python.exe tools/perf/win32_area_check.py

    python tools\\perf\\win32_area_check.py          (on Windows)

Prints whether every crop equals the full render's crop (inside, over each
edge, outside), then the time of a full render + crop (the old path) and of
an area render (the new path) for the minigame panel, the classic strip and
a dialog patch. Under Wine the times say little about real Windows.
"""

import ctypes
import os
import sys
import time
from ctypes import wintypes

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

import numpy as np  # noqa: E402

from platforms import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.GetDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


def paint(hwnd, w, h):
    """Blocks of different colours: every pixel row and column differ."""
    hdc = user32.GetDC(hwnd)
    step = 20
    for y in range(0, h, step):
        for x in range(0, w, step):
            colour = ((x * 7) % 256) | (((y * 5) % 256) << 8) | ((((x + y) * 3) % 256) << 16)
            brush = gdi32.CreateSolidBrush(colour)
            r = wintypes.RECT(x, y, x + step, y + step)
            user32.FillRect(hdc, ctypes.byref(r), brush)
            gdi32.DeleteObject(brush)
    user32.ReleaseDC(hwnd, hdc)


def pump(seconds):
    msg = wintypes.MSG()
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)


def timed(fn, n=60):
    fn()
    samples = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t) * 1000)
    samples.sort()
    return samples[len(samples) // 2]


def main():
    width, height = (int(v) for v in (sys.argv[1] if len(sys.argv) > 1 else "1280x720").split("x"))
    proc = WNDPROC(lambda h, m, wp, lp: user32.DefWindowProcW(h, m, wp, lp))
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc
    wc.hInstance = kernel32.GetModuleHandleW(None)
    wc.lpszClassName = "FishbotAreaCheck"
    user32.RegisterClassW(ctypes.byref(wc))
    WS_POPUP, WS_VISIBLE = 0x80000000, 0x10000000
    hwnd = user32.CreateWindowExW(0, wc.lpszClassName, "area check", WS_POPUP | WS_VISIBLE,
                                  0, 0, width, height, None, None, wc.hInstance, None)
    assert hwnd, ctypes.get_last_error()
    pump(0.3)
    _, _, w, h = win32.get_window_rect(hwnd)
    paint(hwnd, w, h)
    pump(0.3)
    full = win32.render_window(hwnd, w, h)
    assert full is not None, "render_window failed"
    ok = True
    checks = {
        "inside": ((100, 80, 120, 80), lambda p: np.array_equal(p[:, :, :3], full[80:160, 100:220, :3])),
        "panel": ((w // 2 - 130, h // 3, 260, 200),
                  lambda p: np.array_equal(p[:, :, :3], full[h // 3:h // 3 + 200, w // 2 - 130:w // 2 + 130, :3])),
        "right/bottom edge": ((w - 5, h - 5, 20, 20),
                              lambda p: np.array_equal(p[:5, :5, :3], full[h - 5:, w - 5:, :3])
                              and not p[5:, :, :3].any() and not p[:, 5:, :3].any()),
        "left/top edge": ((-3, -2, 10, 10),
                          lambda p: np.array_equal(p[2:, 3:, :3], full[:8, :7, :3])
                          and not p[:2, :, :3].any() and not p[:, :3, :3].any()),
        "whole window": ((0, 0, w, h), lambda p: np.array_equal(p[:, :, :3], full[:, :, :3])),
    }
    for name, (rect, check) in checks.items():
        part = win32.render_window_area(hwnd, *rect)
        good = part is not None and part.shape == (rect[3], rect[2], 4) and check(part)
        ok &= good
        print(f"{'OK ' if good else 'BAD'} {name} {rect}")
    outside = win32.render_window_area(hwnd, w + 10, 0, 10, 10)
    ok &= outside is None
    print(f"{'OK ' if outside is None else 'BAD'} outside -> None")
    print(f"pattern rows differ: {not np.array_equal(full[0], full[30])}")
    for name, rect in (("panel 260x200", (w // 2 - 130, h // 3, 260, 200)),
                       ("classic strip", (w // 2 - 125, 0, 250, h // 2)), ("patch 40x16", (600, 400, 40, 16))):
        x, y, cw, ch = rect
        old = timed(lambda: np.ascontiguousarray(win32.render_window(hwnd, w, h)[y:y + ch, x:x + cw, :3]))
        new = timed(lambda: np.ascontiguousarray(win32.render_window_area(hwnd, *rect)[:, :, :3]))
        print(f"{name:14} full render + crop {old:7.3f} ms   area render {new:7.3f} ms")
    user32.DestroyWindow(hwnd)
    print("ALL OK" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
