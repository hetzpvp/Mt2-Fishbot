"""Micro-bench of the recognition hot spots on the recorded fixtures.

Times single functions the bots call in their loops: no window, no input.
Frames are the real fixtures (tests/fixtures/...) or the simulator's
rendered windows; full-window cases are also run on the frame resized to
1280x720 and 1920x1080 (labeled "@720p" / "@1080p": a cost probe, the
detection result on a resized frame is not a test result).

    .venv/bin/python tools/perf/bench_detect.py --label base
    .venv/bin/python tools/perf/bench_detect.py --only quest classic

Each line: median / p95 / mean ms over n calls (nearest rank, warmup
excluded), and the result's summary (so a change that alters a result
shows up here too). Results go to dist/perf/<label>-detect.json.
"""

import argparse
import glob
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ROOT, save, setup_paths, timeit  # noqa: E402

setup_paths()
from _stubs import install  # noqa: E402

install()

import cv2  # noqa: E402
import numpy as np  # noqa: E402

cv2.setNumThreads(1)

FIX = os.path.join(ROOT, "tests", "fixtures")
SIZES = {"@720p": (1280, 720), "@1080p": (1920, 1080)}


def img(*parts):
    path = os.path.join(FIX, *parts)
    frame = cv2.imread(path)
    if frame is None:
        raise FileNotFoundError(path)
    return frame


def resized(frame, size):
    return cv2.resize(frame, size, interpolation=cv2.INTER_LINEAR)


def summary(value):
    """Short, comparable text of a function's result."""
    if value is None:
        return "None"
    if isinstance(value, (bool, int, float, str)):
        return repr(value)
    if isinstance(value, dict):
        keys = sorted(value)[:4]
        return "{" + ", ".join(f"{k}={value[k]!r}"[:40] for k in keys) + "}"
    if isinstance(value, (list, tuple)):
        return f"{type(value).__name__}[{len(value)}] " + summary(value[0])[:60] if value else "[]"
    for attr in ("board_mask", "grid_found", "piece_id", "board"):
        if hasattr(value, attr):
            return f"{type(value).__name__}({attr}={getattr(value, attr)!r})"
    return type(value).__name__


CASES = {}


def case(group):
    def deco(fn):
        CASES.setdefault(group, []).append(fn)
        return fn
    return deco


# ------------------------------------------------------------------ fishing

@case("quest")
def quest_dialog_find(run):
    import quest_dialog
    hud = img("golden_tuna", "normal_hud_800x600.png")
    dlg = img("golden_tuna", "dialog_open_800x600.png")
    run("quest.find no dialog 800x600", lambda: quest_dialog.find(hud))
    for tag, size in SIZES.items():
        f = resized(hud, size)
        run(f"quest.find no dialog {tag}", lambda f=f: quest_dialog.find(f))
    run("quest.find dialog 800x600", lambda: quest_dialog.find(dlg))
    win = img("real_client", "window_1050.png")
    for tag, size in SIZES.items():
        f = resized(win, size)
        run(f"quest.find fishing window {tag}", lambda f=f: quest_dialog.find(f))


def classic_sequence(name):
    import json
    import re
    base = os.path.join(FIX, "classic_views")
    with open(os.path.join(base, "labels.json")) as f:
        label = json.load(f)["sequences"][name]
    files = sorted(glob.glob(os.path.join(base, name, "*.png")))
    frames = [(float(re.findall(r"_([0-9.]+)\.png$", p)[0]), cv2.imread(p)) for p in files]
    return frames, label


def padded_strips(frames, label):
    """Each cut placed in the 250 x h/2 strip the bite wait grabs."""
    w, h = label["window"]
    pad = np.full((h // 2, 250, 3), 90, np.uint8)
    x0, y0 = label["strip_x"], label["strip_y"]
    out = []
    for t, cut in frames:
        strip = pad.copy()
        strip[y0:y0 + cut.shape[0], x0:x0 + cut.shape[1]] = cut
        out.append((t, strip))
    return out, w, h


@case("classic")
def classic_parts(run):
    from bite_bubble import AppearWatch, find_bite_bubble
    for name in ("water_far", "snow_far", "cast_landing"):
        frames, label = classic_sequence(name)
        strips, w, h = padded_strips(frames, label)
        left = w // 2 - 125
        i = [0]

        def bubble():
            t, s = strips[i[0] % len(strips)]
            i[0] += 1
            return find_bite_bubble(s, w, h, left)
        run(f"find_bite_bubble {name} {w}x{h}", bubble)
        watch = AppearWatch()
        j = [0]

        def appear():
            # time runs on: 20 ms polls, the sequence repeats (a reset on a scene cut)
            t = j[0] * 0.02
            s = strips[j[0] % len(strips)][1]
            j[0] += 1
            return watch.feed(s, w, h, left, now=t)
        run(f"AppearWatch.feed {name} {w}x{h}", appear, n=200)


@case("classic")
def classic_poll(run):
    """Whole bite-wait polls with the 20 ms sleep removed: ms per poll."""
    import fishing_bot
    from fishing_bot import FishingBot
    from test_review_fixes import quiet_bot
    for name, known in (("cast_landing", None), ("cast_landing", 1.0)):
        frames, label = classic_sequence(name)
        strips, w, h = padded_strips(frames, label)
        FishingBot._classic_fish_scaled_cache = None
        FishingBot._classic_fish_last_scale = known
        _, bot, _ = quiet_bot({"classic_fishing_delay": 0.0})
        bot._classic_scale = known
        bot._last_frame_usable = True
        k = [0]

        def capture(*_a, **_kw):
            k[0] += 1
            return strips[k[0] % len(strips)][1]
        bot.capture_window_region = capture
        bot.window_manager.get_window_rect = lambda: (0, 0, w, h)
        real_sleep = fishing_bot.time.sleep
        fishing_bot.time.sleep = lambda s: None
        try:
            bot.wait_for_classic_fish(timeout=0.3)    # warmup, builds the scale cache
            k[0] = 0
            t = time.perf_counter()
            found = bot.wait_for_classic_fish(timeout=2.0)
            dt = time.perf_counter() - t
        finally:
            fishing_bot.time.sleep = real_sleep
        polls = max(1, k[0])
        tag = "no known scale" if known is None else f"known scale {known}"
        run.record(f"classic poll {name} {w}x{h} {tag}",
                   {"median_ms": round(1000 * dt / polls, 3), "p95_ms": None, "mean_ms": round(1000 * dt / polls, 3),
                    "n": polls}, summary(found))
    FishingBot._classic_fish_scaled_cache = None
    FishingBot._classic_fish_last_scale = None


def inventory_bot():
    from test_review_fixes import quiet_bot
    _, bot, _ = quiet_bot({})
    return bot


@case("inventory")
def inventory(run):
    from fishing_bot import FishingBot
    bot = inventory_bot()
    strips = {"real 0360": img("real_client", "inventory_0360.png"),
              "dead w2": img("dead_fish", "w2_strip.png")}
    for name, strip in strips.items():
        run(f"_identify_item full strip {name} {strip.shape[1]}x{strip.shape[0]}",
            lambda s=strip: bot._identify_item(s, None, None, None))
        run(f"_scan_empty_slots {name}", lambda s=strip: bot._scan_empty_slots(s))
        gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
        run(f"_changed_box {name}", lambda s=strip, g=gray: FishingBot._changed_box(g, s))
        roi = (40, 40, 88, 88)
        run(f"_identify_item 48px roi {name}", lambda s=strip: bot._identify_item(s, None, roi, None))


@case("fishing_window")
def fishing_window(run):
    from fish_detector import FishDetector, WindowLearner
    det = FishDetector()
    win = img("real_client", "window_1050.png")
    frames = {"native": win, **{t: resized(win, s) for t, s in SIZES.items()}}
    bot = inventory_bot()
    for tag, f in frames.items():
        run(f"find_fishing_window_bounds {tag}", lambda f=f: det.find_fishing_window_bounds(f, observe_only=True))
        run(f"cvtColor HSV full {tag}", lambda f=f: cv2.cvtColor(f, cv2.COLOR_BGR2HSV))
        run(f"_known_panel_in {tag}", lambda f=f: bot._known_panel_in(f))
        run(f"_find_with_other_profiles {tag}", lambda f=f: bot._find_with_other_profiles(f))
        other = f.copy()
        other[10:60, 10:60] = 255
        run(f"WindowLearner.learn {tag}", lambda f=f, o=other: WindowLearner().learn(f, o))
    panel = img("real_client", "panel_0434.png")
    run("detect_window_and_fish panel 0434", lambda: det.detect_window_and_fish(panel))


# ------------------------------------------------------------------- jigsaw

def jigsaw_frames():
    import test_jigsaw_sim  # noqa: F401  (stubs, sim geometry)
    from minigame_sim.jigsaw_game import JigsawGame
    game = JigsawGame(seed=3)
    return game, game.render()


@case("jigsaw")
def jigsaw(run):
    import test_jigsaw_sim as jsim
    from jigsaw_detector import JigsawDetector
    game, frame = jigsaw_frames()
    det = JigsawDetector()
    h, w = frame.shape[:2]
    run(f"detect_grid full sim {w}x{h}", lambda: det.detect_grid(frame))
    area = det.board_area(w, h)
    if area is not None:
        x, y, aw, ah = area
        crop = frame[y:y + ah, x:x + aw].copy()
        run(f"detect_grid board crop {aw}x{ah}", lambda: det.detect_grid(crop, (x, y), (w, h)))
    run("detect_cursor_piece no piece", lambda: det.detect_cursor_piece(frame, (400, 300)))
    for tag, size in SIZES.items():
        f = resized(frame, size)
        d2 = JigsawDetector()
        run(f"detect_grid full sim {tag}", lambda f=f, d2=d2: d2.detect_grid(f))
    for name in ("client1_empty_board.png", "client2_full_board.png"):
        f = img("jigsaw_grid", name)
        d3 = JigsawDetector()
        run(f"detect_grid fixture {name}", lambda f=f, d3=d3: d3.detect_grid(f))
    _ = jsim


@case("dialogs")
def dialogs(run):
    import dialog_watch
    before = cv2.cvtColor(img("dialogs", "result_before.png"), cv2.COLOR_BGR2GRAY)
    up = cv2.cvtColor(img("dialogs", "result_up_1.png"), cv2.COLOR_BGR2GRAY)
    run(f"find_dialogs result fixture {up.shape[1]}x{up.shape[0]}", lambda: dialog_watch.find_dialogs(before, up))
    game, frame = jigsaw_frames()
    for tag, size in SIZES.items():
        g = cv2.cvtColor(resized(frame, size), cv2.COLOR_BGR2GRAY)
        g2 = g.copy()
        g2[200:300, 300:600] = 40
        run(f"find_dialogs sim window {tag}", lambda g=g, g2=g2: dialog_watch.find_dialogs(g, g2))


# --------------------------------------------------------------------- main

class Runner:
    def __init__(self, n, min_time):
        self.n, self.min_time = n, min_time
        self.results = {}

    def __call__(self, name, fn, n=None):
        try:
            value = fn()
            stats = timeit(fn, n=n or self.n, min_time=self.min_time)
        except Exception as e:  # a case that breaks must not hide the others
            self.record(name, None, f"ERROR {type(e).__name__}: {e}"[:120])
            return
        self.record(name, stats, summary(value))

    def record(self, name, stats, result):
        self.results[name] = {"stats": stats, "result": result}
        if stats is None:
            print(f"{name:58} {result}", flush=True)
            return
        p95 = "-" if stats["p95_ms"] is None else f"{stats['p95_ms']:8.3f}"
        print(f"{name:58} {stats['median_ms']:8.3f} {p95:>8} {stats['mean_ms']:8.3f} {stats['n']:5}  "
              f"{result[:60]}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", choices=sorted(CASES), help="groups to run (default: all)")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--min-time", type=float, default=0.3)
    ap.add_argument("--label", default="run")
    args = ap.parse_args()
    run = Runner(args.n, args.min_time)
    print(f"{'case':58} {'median':>8} {'p95':>8} {'mean':>8} {'n':>5}  result")
    for group in args.only or sorted(CASES):
        for fn in CASES[group]:
            try:
                fn(run)
            except Exception as e:
                run.record(f"{group}:{fn.__name__}", None, f"ERROR {type(e).__name__}: {e}"[:120])
    path = save(f"{args.label}-detect", {"bench": "detect", "args": vars(args), "results": run.results})
    print("saved", path)


if __name__ == "__main__":
    main()
