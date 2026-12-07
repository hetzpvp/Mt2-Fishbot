"""Jigsaw throughput and CPU with 1..N simulated clients, headless.

The real JigsawBot plays tests/test_jigsaw_sim's simulated windows on one
shared desktop (one cursor, one focus, the real utils.input_lock), with the
bot's own default timings (not the zeroed test timings) and a game that
reads the mouse once per 60 fps frame and answers with a short delay, like
the real client. The greedy stand-in solver picks the moves (the DP tables
take minutes to build); that changes which moves are made, not how long the
input takes. Runs a fixed time after a warmup so crates/min is comparable.

    .venv/bin/python tools/perf/bench_jigsaw.py --windows 1 2 4 --seconds 90 --label base

Prints crates/min (per window and total), placements, discards, completed
boards, lost and misdirected clicks (misdirected must stay 0), errors the
game saw, pauses, CPU, and the input lock's busy share and wait times.
Results go to dist/perf/<label>-jigsaw.json.
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import CpuMeter, LockSites, lock_summary, save, setup_paths  # noqa: E402

setup_paths()
import test_jigsaw_sim as jsim  # noqa: E402  (installs the stubs)
from minigame_sim.jigsaw_game import JigsawGame, W  # noqa: E402
from jigsaw_bot import JigsawBot  # noqa: E402
import utils  # noqa: E402

SITES = False

# Only the geometry of the simulated window; every timing is the bot's default.
GEOMETRY = {k: jsim.CONFIG[k] for k in ("confirm_button_pos", "jigsaw_grid_bounds", "inv_page_1_pos",
                                         "inv_page_2_pos", "capture_backend")}
# What session_setup.default_config gives a player for the jigsaw timings.
PLAYER = {"jigsaw_action_delay": 0.15, "timing_cursor_settle": 0.012}


def one_run(windows: int, seconds: float, seed: int, warmup: float, hand_grid: bool = False,
            place_delay: float = 0.05, lend: bool = True, late_first: float = 0.0,
            place_dialog: bool = False) -> dict:
    jsim.CONFIG = dict(GEOMETRY, **PLAYER)     # Rig merges its CONFIG under ours
    jsim.CONFIG["jigsaw_lend_mouse_in_waits"] = lend
    if not hand_grid:
        # the real Fish Puzzle window drawn, found by the bot (auto grid), as for players
        jsim.CONFIG["jigsaw_grid_bounds"] = None
    games = [JigsawGame(left=i * W, seed=seed + i, dialog_delay=(0.02, 0.045),
                        piece_delay=(late_first, late_first) if i == 0 and late_first else (0.04, 0.08),
                        place_delay=place_delay, place_dialog=place_dialog, result_delay=0.3, puzzle_at=None if hand_grid else (20, 20))
             for i in range(windows)]
    rig = jsim.Rig(games, switch_delay=0.017, input_frame=1 / 60)
    for bot in rig.bots:
        # the Rig zeroes these for quick tests; the bench keeps the bot's own
        bot._SWITCH_SETTLE = JigsawBot._SWITCH_SETTLE
        bot._PARK_SETTLE = JigsawBot._PARK_SETTLE
    meter = CpuMeter()
    sites = LockSites(utils.input_lock).install() if SITES else None
    keys = ("opened", "placed", "discarded", "completed", "page_clicks", "early_confirms")
    state = {"t0": None, "base": None}

    def desk():
        d = rig.desktop
        return {"misdirected": d.misdirected, "lost_inputs": d.lost_inputs, "switches": d.switches}

    def until():
        now = time.perf_counter()
        if state["t0"] is None:
            for i, t in enumerate(rig.threads):
                t.name = f"JigsawBot-{i + 1}"
            state["t0"] = now
        if state["base"] is None:
            if now - state["t0"] < warmup:
                return False
            state["base"] = [{k: getattr(g, k) for k in keys} for g in games]
            state["base_desk"] = desk()
            state["base_err"] = [len(g.errors) for g in games]
            utils.input_lock.reset_stats()
            if sites:
                sites.reset()
            meter.start()
            meter.sample_names()
            state["t1"] = now
        meter.poll()
        return now - state["t1"] >= seconds

    rig.run(until, timeout=warmup + seconds + 30)
    cpu = meter.stop()
    lock = lock_summary(utils.input_lock.stats())
    minutes = cpu["wall_s"] / 60.0
    per = []
    for g, base, err0 in zip(games, state["base"], state["base_err"]):
        d = {k: getattr(g, k) - base[k] for k in keys}
        d["errors"] = g.errors[err0:][:5]
        d["crates_per_min"] = round(d["opened"] / minutes, 2)
        per.append(d)
    dk = {k: v - state["base_desk"][k] for k, v in desk().items()}
    bot_cpu = sum(v for k, v in cpu["threads"].items() if k.startswith("JigsawBot"))
    total = sum(p["opened"] for p in per)

    def tot(k):
        return sum(p[k] for p in per)

    return {"windows": windows, "seconds": round(cpu["wall_s"], 1), "warmup": warmup, "crates": total,
            "crates_per_min_total": round(total / minutes, 2),
            "crates_per_min_window": round(total / minutes / windows, 2),
            "placed": tot("placed"), "discarded": tot("discarded"), "completed": tot("completed"),
            "errors": sum(len(p["errors"]) for p in per), "pauses": sum(1 for _, p in rig.pauses if p),
            **dk, "cpu_pct": round(cpu["cpu_pct"], 1), "bot_cpu_s": round(bot_cpu, 2),
            "bot_cpu_pct_per_window": round(100 * bot_cpu / cpu["wall_s"] / windows, 1),
            "cpu_threads": cpu["threads"], "lock": lock, "lock_sites": sites.report() if sites else None, "per_window": per,
            "last_logs": rig.logs[-6:]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--windows", type=int, nargs="+", default=[1, 2, 4])
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--warmup", type=float, default=8.0)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--place-delay", type=float, default=0.05,
                    help="seconds the game takes to show a placed piece (server round trip)")
    ap.add_argument("--place-dialog", action="store_true",
                    help="the game asks \"Place the piece here?\" (the sim's place delay only applies then)")
    ap.add_argument("--no-lend", action="store_true",
                    help="jigsaw_lend_mouse_in_waits off: the round keeps the mouse in its waits (before 2026-12-07)")
    ap.add_argument("--late-first", type=float, default=0.0,
                    help="the first window's pieces come this many seconds after the Yes (a laggy client)")
    ap.add_argument("--hand-grid", action="store_true",
                    help="the sim's own board look with a grid set by hand (the bot then looks for the "
                         "puzzle window every 2 s) instead of the real puzzle window")
    ap.add_argument("--seed", type=int, default=10)
    ap.add_argument("--label", default="run")
    ap.add_argument("--lock-sites", action="store_true", help="book lock holds to the code that took them")
    args = ap.parse_args()
    global SITES
    SITES = args.lock_sites
    results = []
    print(f"{'N':>2} {'run':>3} {'c/min/w':>7} {'c/min':>6} {'place':>5} {'disc':>4} {'done':>4} {'err':>3} "
          f"{'paus':>4} {'wrong':>5} {'lost':>4} {'cpu%':>6} {'bot%/w':>6} {'lock%':>5} {'wait50':>6} {'wait95':>6}")
    for n in args.windows:
        for r in range(args.runs):
            res = one_run(n, args.seconds, args.seed + 100 * r, args.warmup, args.hand_grid, args.place_delay,
                          not args.no_lend, args.late_first, args.place_dialog)
            res["run"] = r
            results.append(res)
            lk = res["lock"]
            print(f"{n:2} {r:3} {res['crates_per_min_window']:7.2f} {res['crates_per_min_total']:6.2f} "
                  f"{res['placed']:5} {res['discarded']:4} {res['completed']:4} {res['errors']:3} "
                  f"{res['pauses']:4} {res['misdirected']:5} {res['lost_inputs']:4} {res['cpu_pct']:6.1f} "
                  f"{res['bot_cpu_pct_per_window']:6.1f} {lk['busy_pct']:5.1f} {lk['wait_p50_ms']:6.1f} "
                  f"{lk['wait_p95_ms']:6.1f}", flush=True)
    for res in results:
        for row in res.get("lock_sites") or []:
            print(f"   N={res['windows']} {row['hold_s']:7.2f}s held {row['count']:5}x avg {row['hold_avg_ms']:6.1f} ms max {row['hold_max_ms']:7.1f}  wait {row['wait_s']:6.2f}s  {row['site']}")
    path = save(f"{args.label}-jigsaw", {"bench": "jigsaw", "args": vars(args), "results": results})
    print("saved", path)


if __name__ == "__main__":
    main()
