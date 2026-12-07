"""Classic bite wait with several windows: N bots in threads run the real
wait_for_classic_fish (real 20 ms sleeps) on recorded frames, and the gaps
between their frame grabs are measured. Shows whether the shared Python
interpreter (GIL) makes classic polls late as windows are added.

    .venv/bin/python tools/perf/bench_classic_threads.py --windows 1 2 4 8 --seconds 15
"""

import argparse
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import setup_paths, quantile, save, CpuMeter  # noqa: E402

setup_paths()

import bench_detect  # noqa: E402
from fishing_bot import FishingBot  # noqa: E402
from test_review_fixes import quiet_bot  # noqa: E402


def one_run(windows: int, seconds: float, known) -> dict:
    frames, label = bench_detect.classic_sequence("water_far")
    strips, w, h = bench_detect.padded_strips(frames, label)
    FishingBot._classic_fish_scaled_cache = None
    FishingBot._classic_fish_last_scale = known
    grabs = [[] for _ in range(windows)]
    bots = []
    for i in range(windows):
        _, bot, _ = quiet_bot({"classic_fishing_delay": 0.0})
        bot._classic_scale = known
        bot._last_frame_usable = True
        k = [i * 7]

        def capture(*_a, _k=k, _g=grabs[i], **_kw):
            _g.append(time.perf_counter())
            _k[0] += 1
            return strips[_k[0] % len(strips)][1]
        bot.capture_window_region = capture
        bot.window_manager.get_window_rect = lambda: (0, 0, w, h)
        bots.append(bot)
    bots[0].wait_for_classic_fish(timeout=0.3)          # builds the shared scale cache
    for g in grabs:
        g.clear()
    stop = time.perf_counter() + seconds

    def play(bot):
        while time.perf_counter() < stop:
            bot._classic_scale = known
            bot.wait_for_classic_fish(timeout=max(0.05, stop - time.perf_counter()))
    meter = CpuMeter()
    meter.start()
    threads = [threading.Thread(target=play, args=(b,), name=f"Classic-W{i + 1}") for i, b in enumerate(bots)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    cpu = meter.stop()
    gaps = sorted(1000 * (b - a) for g in grabs for a, b in zip(g, g[1:]) if b - a < 1.0)
    polls = sum(len(g) for g in grabs)
    FishingBot._classic_fish_scaled_cache = None
    FishingBot._classic_fish_last_scale = None
    return {"windows": windows, "known_scale": known, "polls_per_s_window": round(polls / seconds / windows, 1),
            "gap_p50_ms": round(quantile(gaps, 0.5), 1), "gap_p95_ms": round(quantile(gaps, 0.95), 1),
            "gap_p99_ms": round(quantile(gaps, 0.99), 1), "gap_max_ms": round(gaps[-1], 1) if gaps else 0,
            "cpu_pct": round(cpu["cpu_pct"], 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", type=int, nargs="+", default=[1, 2, 4, 8])
    ap.add_argument("--seconds", type=float, default=15.0)
    ap.add_argument("--label", default="classic-threads")
    args = ap.parse_args()
    results = []
    print(" N  scale    polls/s/w  gap p50   p95    p99    max    cpu%")
    for known in (None, 1.0):
        for n in args.windows:
            r = one_run(n, args.seconds, known)
            results.append(r)
            print(f"{n:2}  {'unknown' if known is None else 'known  '}  {r['polls_per_s_window']:8.1f}  "
                  f"{r['gap_p50_ms']:6.1f} {r['gap_p95_ms']:6.1f} {r['gap_p99_ms']:6.1f} {r['gap_max_ms']:6.1f}  "
                  f"{r['cpu_pct']:6.1f}")
    save(f"{args.label}-classic", {"bench": "classic_threads", "results": results})


if __name__ == "__main__":
    main()
