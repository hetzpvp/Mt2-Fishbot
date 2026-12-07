"""Window capture cost, on a private display (never the desktop).

Linux: starts its own Xvfb, opens one window of the size asked for, fills it
with noise and times the X11 calls the bots make per frame
(platforms/x11.py): the area render of the minigame panel and the classic
strip, the full-window render, is_window and the window rect. Then N
threads grab the panel flat out at once, like N bots, to show how the cost
scales (python-xlib reads replies in Python, holding the GIL).

    .venv/bin/python tools/perf/bench_capture.py --label base
    .venv/bin/python tools/perf/bench_capture.py --size 1920x1080 --threads 1 2 4 8

Windows (or the Windows Python under Wine): times platforms/win32.py's
render_window of a window found by title, and screen_capture's crop path.

    python tools/perf/bench_capture.py --win32-title "Notepad"

Results go to dist/perf/<label>-capture.json.
"""

import argparse
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import CpuMeter, quantile, save, setup_paths, timeit  # noqa: E402

setup_paths()

import numpy as np  # noqa: E402

CROPS = {"panel 260x200": (500, 250, 260, 200), "classic strip 250 x h/2": None, "patch 40x16": (600, 400, 40, 16)}


def start_xvfb(size):
    for num in range(140, 200):
        if not os.path.exists(f"/tmp/.X11-unix/X{num}") and not os.path.exists(f"/tmp/.X{num}-lock"):
            break
    proc = subprocess.Popen(["Xvfb", f":{num}", "-screen", "0", f"{size[0] + 100}x{size[1] + 100}x24", "-nolisten",
                             "tcp"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.environ["DISPLAY"] = f":{num}"
    for _ in range(100):
        if os.path.exists(f"/tmp/.X11-unix/X{num}"):
            break
        time.sleep(0.05)
    time.sleep(0.2)
    return proc


def make_window(size):
    from Xlib import X, display
    d = display.Display()
    screen = d.screen()
    win = screen.root.create_window(0, 0, size[0], size[1], 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
                                    background_pixel=screen.white_pixel)
    win.map()
    d.sync()
    gc = win.create_gc()
    rng = np.random.default_rng(1)
    rows = max(1, 60000 // size[0])   # one request stays under 65535 words
    for y in range(0, size[1], rows):
        h = min(rows, size[1] - y)
        block = rng.integers(0, 256, (h, size[0], 4), dtype=np.uint8)
        win.put_image(gc, 0, y, size[0], h, X.ZPixmap, screen.root_depth, 0, block.tobytes())
    d.sync()
    return d, win


def linux(args, results):
    size = tuple(int(v) for v in args.size.split("x"))
    xvfb = start_xvfb(size)
    try:
        d, win = make_window(size)
        from platforms import x11
        handle = win.id
        crops = dict(CROPS)
        crops["classic strip 250 x h/2"] = (size[0] // 2 - 125, 0, 250, size[1] // 2)
        for name, rect in crops.items():
            results[f"render_window_area {name}"] = timeit(lambda r=rect: x11.render_window_area(handle, *r),
                                                           n=args.n, min_time=0.3)
        results[f"render_window full {size[0]}x{size[1]}"] = timeit(
            lambda: x11.render_window(handle, *size), n=max(10, args.n // 3), min_time=0.3)
        results["is_window"] = timeit(lambda: x11.is_window(handle), n=args.n, min_time=0.2)
        results["get_window_rect"] = timeit(lambda: x11.get_window_rect(handle), n=args.n, min_time=0.2)
        rect = crops["panel 260x200"]
        for n in args.threads:
            stop = time.perf_counter() + args.seconds
            counts = [0] * n
            lat = [[] for _ in range(n)]

            def worker(i):
                while time.perf_counter() < stop:
                    t = time.perf_counter()
                    x11.is_window(handle)            # what each bot grab asks first
                    x11.render_window_area(handle, *rect)
                    lat[i].append(time.perf_counter() - t)
                    counts[i] += 1

            meter = CpuMeter().start()
            threads = [threading.Thread(target=worker, args=(i,), name=f"grab-{i}") for i in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            cpu = meter.stop()
            alll = [v for row in lat for v in row]
            results[f"{n} threads panel grabs flat out"] = {
                "grabs_per_s_total": round(sum(counts) / args.seconds), "per_thread": round(sum(counts) / args.seconds / n),
                "median_ms": round(1000 * quantile(alll, 0.5), 3), "p95_ms": round(1000 * quantile(alll, 0.95), 3),
                "cpu_pct": round(cpu["cpu_pct"], 1)}
    finally:
        xvfb.terminate()


def win32(args, results):
    import platforms
    from platforms import win32 as w32
    handle = None
    for w in platforms.list_windows():
        if args.win32_title.lower() in (getattr(w, "title", "") or "").lower():
            handle = platforms.window_handle(w)
            break
    if handle is None:
        raise SystemExit(f"no window titled like {args.win32_title!r}")
    rect = w32.get_window_rect(handle)
    _, _, ww, wh = rect
    results[f"render_window full {ww}x{wh}"] = timeit(lambda: w32.render_window(handle, ww, wh), n=args.n, min_time=1.0)
    if hasattr(w32, "render_window_area"):
        for name, r in CROPS.items():
            if r is None:
                r = (ww // 2 - 125, 0, 250, wh // 2)
            results[f"render_window_area {name}"] = timeit(lambda r=r: w32.render_window_area(handle, *r),
                                                           n=args.n, min_time=1.0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--size", default="1280x720")
    ap.add_argument("--threads", type=int, nargs="+", default=[1, 2, 4, 8])
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--win32-title")
    ap.add_argument("--label", default="run")
    args = ap.parse_args()
    results = {}
    if args.win32_title:
        win32(args, results)
    else:
        linux(args, results)
    for k, v in results.items():
        print(f"{k:42} {v}")
    print("saved", save(f"{args.label}-capture", {"bench": "capture", "args": vars(args), "results": results}))


if __name__ == "__main__":
    main()
