"""Fishing throughput and CPU with 1..N simulated clients, headless.

The real FishingBot loop plays the realistic simulated client
(tools/minigame_sim/bench.py REALISTIC: real timing, quick skip on the horse,
auto handling) on one shared simulated desktop: one cursor, one keyboard,
one focus, the real utils.input_lock. Runs for a fixed time so games/min is
comparable between runs.

    .venv/bin/python tools/perf/bench_fishing.py --windows 1 2 4 8 --seconds 120 --label base
    .venv/bin/python tools/perf/bench_fishing.py --windows 4 --seconds 60 --runs 3

Per window count it prints games/min (per window and total), hits, misses,
clicks inside the game's cooldown, misdirected input and lost clicks (must
stay 0), process and bot-thread CPU, and the input lock's busy share and
wait times. Results go to dist/perf/<label>-fishing.json.

The simulated game renders its frames in the bot threads (game.grab), so the
bot-thread CPU includes the simulator's drawing; compare runs with each
other, not with a real client.
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import CpuMeter, LockSites, lock_summary, quantile, save, setup_paths  # noqa: E402

setup_paths()
from _stubs import install  # noqa: E402

install()

from minigame_sim.bench import realistic_config, realistic_game  # noqa: E402
from minigame_sim.desktop import FishingDesktop  # noqa: E402
from fishing_bot import FishingBot  # noqa: E402
import utils  # noqa: E402

SITES = False


def peak_rss_mb() -> float:
    """Peak resident memory of this process so far (VmHWM), MB."""
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmHWM:"):
                return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return 0.0


def one_run(windows: int, seconds: float, seed: int, warmup: float, lend: bool = True) -> dict:
    """Plays ``warmup`` s (startup: page reads, first drops), then counts ``seconds`` s."""
    FishingBot._shared_learned_profile = None
    FishingBot._shared_recast_wait = None
    FishingBot._known_profiles = []
    desktop = FishingDesktop(switch_delay=0.017, seed=seed, click_latency=(0.015, 0.035))
    games = []
    for i in range(windows):
        game = realistic_game(seed=seed + i)
        games.append(game)
        desktop.add(game, realistic_config(game, lend_mouse_in_waits=lend))
    meter = CpuMeter()
    sites = LockSites(utils.input_lock).install() if SITES else None
    state = {"t0": None, "base": None, "base_desk": None}

    def desk_counts():
        return (desktop.misdirected_keys + desktop.misdirected_clicks, desktop.clicks_lost, desktop.switches)

    def until():
        now = time.perf_counter()
        if state["t0"] is None:
            for i, t in enumerate(desktop.threads):
                t.name = f"FishingBot-W{i + 1}"
            state["t0"] = now
        if state["base"] is None:
            if now - state["t0"] < warmup:
                return False
            state["base"] = [dict(g.stats) for g in games]
            state["base_desk"] = desk_counts()
            utils.input_lock.reset_stats()
            if sites:
                sites.reset()
            meter.start()
            meter.sample_names()
            state["t1"] = now
        meter.poll()
        return now - state["t1"] >= seconds

    desktop.run(until, timeout=warmup + seconds + 30)
    cpu = meter.stop()
    lock = lock_summary(utils.input_lock.stats())
    minutes = cpu["wall_s"] / 60.0
    per = []
    keys = ("games", "caught", "hits", "misses", "clicks_ignored", "timeouts", "empty_catches", "casts",
            "casts_ignored", "stray_clicks", "dropped", "opened")
    for game, base in zip(games, state["base"]):
        d = {k: game.stats.get(k, 0) - base.get(k, 0) for k in keys}
        d["early_clicks"] = d.pop("clicks_ignored")
        d["games_per_min"] = round(d["games"] / minutes, 2)
        per.append(d)
    wrong, lost, switches = (a - b for a, b in zip(desk_counts(), state["base_desk"]))
    bot_cpu = sum(v for k, v in cpu["threads"].items() if k.startswith("FishingBot"))
    total_games = sum(p["games"] for p in per)

    def tot(k):
        return sum(p[k] for p in per)

    return {"windows": windows, "seconds": round(cpu["wall_s"], 1), "warmup": warmup, "games": total_games,
            "games_per_min_total": round(total_games / minutes, 2),
            "games_per_min_window": round(total_games / minutes / windows, 2),
            "misses": tot("misses"), "hits": tot("hits"), "timeouts": tot("timeouts"),
            "early_clicks": tot("early_clicks"), "caught": tot("caught"), "dropped": tot("dropped"),
            "opened": tot("opened"), "misdirected": wrong, "clicks_lost": lost, "switches": switches,
            "cpu_pct": round(cpu["cpu_pct"], 1), "bot_cpu_s": round(bot_cpu, 2),
            "bot_cpu_pct_per_window": round(100 * bot_cpu / cpu["wall_s"] / windows, 1),
            "peak_rss_mb": peak_rss_mb(), "cpu_threads": cpu["threads"], "lock": lock, "lock_sites": sites.report() if sites else None, "per_window": per}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--windows", type=int, nargs="+", default=[1, 2, 4])
    ap.add_argument("--seconds", type=float, default=90.0)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--warmup", type=float, default=25.0, help="seconds played before counting")
    ap.add_argument("--diag", metavar="DIR", default="",
                    help="diagnostic log on, its sessions written under DIR (never the repo's diagnostics/)")
    ap.add_argument("--no-lend", action="store_true",
                    help="lend_mouse_in_waits off: drops keep the mouse while the game answers (before 2026-12-07)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--label", default="run")
    ap.add_argument("--lock-sites", action="store_true", help="book lock holds to the code that took them")
    args = ap.parse_args()
    if args.diag:
        import diag
        sandbox = os.path.abspath(args.diag)
        os.makedirs(sandbox, exist_ok=True)
        diag.program_dir = lambda: sandbox          # sessions and prune stay in the sandbox
        diag.configure(True)
        diag.start_session(reason="bench")
    global SITES
    SITES = args.lock_sites
    results = []
    print(f"{'N':>2} {'run':>3} {'g/min/w':>7} {'g/min':>6} {'hits':>5} {'miss':>4} {'t/o':>3} {'early':>5} "
          f"{'wrong':>5} {'lost':>4} {'cpu%':>6} {'bot%/w':>6} {'lock%':>5} {'wait50':>6} {'wait95':>6}")
    for n in args.windows:
        for r in range(args.runs):
            res = one_run(n, args.seconds, args.seed + 100 * r, args.warmup, not args.no_lend)
            res["run"] = r
            results.append(res)
            lk = res["lock"]
            print(f"{n:2} {r:3} {res['games_per_min_window']:7.2f} {res['games_per_min_total']:6.2f} "
                  f"{res['hits']:5} {res['misses']:4} {res['timeouts']:3} {res['early_clicks']:5} "
                  f"{res['misdirected']:5} {res['clicks_lost']:4} {res['cpu_pct']:6.1f} "
                  f"{res['bot_cpu_pct_per_window']:6.1f} {lk['busy_pct']:5.1f} {lk['wait_p50_ms']:6.1f} "
                  f"{lk['wait_p95_ms']:6.1f}", flush=True)
    for res in results:
        for row in res.get("lock_sites") or []:
            print(f"   N={res['windows']} {row['hold_s']:7.2f}s held {row['count']:5}x avg {row['hold_avg_ms']:6.1f} ms max {row['hold_max_ms']:7.1f}  wait {row['wait_s']:6.2f}s  {row['site']}")
    path = save(f"{args.label}-fishing", {"bench": "fishing", "args": vars(args), "results": results})
    print("saved", path)


if __name__ == "__main__":
    main()
