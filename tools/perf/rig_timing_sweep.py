"""Focus-switch timings on the real-client test rig: the same 4-window
case is played once per setting of utils.KEY_FLUSH / KEY_AFTER_SWITCH /
CLICK_FLUSH, and each run reports throughput and the signs of lost input.
Hidden displays only (tools/realclient), nothing touches the desktop. The
bot's defaults are not changed: the values are set in this process only.

    .venv/bin/python tools/perf/rig_timing_sweep.py fishing --seconds 240
    .venv/bin/python tools/perf/rig_timing_sweep.py jigsaw --seconds 180 --settings base half

Settings (KEY_FLUSH, KEY_AFTER_SWITCH, CLICK_FLUSH) in seconds:
    base    0.06  0.15  0.05   (the bot's values)
    half    0.03  0.08  0.025
    quarter 0.015 0.04  0.012
    zero    0     0     0      (a bound: what the waits are worth at all)

Lost input, per window: casts that brought no game (bait used - games),
minigame misses, quick skips sent again, and the bots' status lines that
say an input had to be sent again ("... again", "still open", "did not
open", ...). The rig is Wine on Linux: input reaches the game differently
from Windows, so the numbers are a guide for an in-game test, not a proof.
"""

import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "tools", "realclient"))
sys.path.insert(0, HERE)
from common import save, setup_paths  # noqa: E402

setup_paths()

import explore  # noqa: E402
from botrun import BotRun  # noqa: E402
from display import HiddenDisplay  # noqa: E402
from rig import RigSession  # noqa: E402

import utils  # noqa: E402

SETTINGS = {
    "base": (0.06, 0.15, 0.05),
    "half": (0.03, 0.08, 0.025),
    "quarter": (0.015, 0.04, 0.012),
    "zero": (0.0, 0.0, 0.0),
}
RESEND = re.compile(r"again|still open|still on the cursor|did not arrive|did not open|not confirmed", re.I)


def fishing_case():
    case = json.loads(json.dumps(explore.CASES["minigame4"]))
    for client in case["scenario"]["clients"]:
        client["items"] = explore.worms(200)          # every window fishes the whole run
        client.pop("ui", None)                         # inventory open everywhere (minigame4 closes one)
    return case


def jigsaw_case():
    """Like tests/realclient/test_jigsaw.py: the puzzle somewhere else on each
    client, empty boards, enough normal crates for the whole run."""
    from session import CONFIRM_800x600, NORMAL_CRATE
    empty = {"board": "reset", "pieces": [], "held": 0, "use_count": 0}
    where = ([10, 10], [300, 10], [10, 330], [300, 330])
    clients = [{"account": acc, "position": explore.spot(i),
                "ui": {"jigsaw": "puzzle", "jigsaw_position": where[i]},
                "items": explore.worms(200) + [{"vnum": NORMAL_CRATE, "count": 80}]}
               for i, acc in enumerate(("admin", "admin2", "admin3", "admin4"))]
    return {"instance": "fish", "kind": "jigsaw",
            "scenario": {"server": {"fish_event": True}, "restart_on_crash": 0, "defaults": {"jigsaw": empty},
                         "clients": clients},
            "bots": {c["account"]: {"confirm_button_pos": CONFIRM_800x600} for c in clients}}


def one_run(kind: str, setting: str, seconds: float, run_root: str) -> dict:
    case = fishing_case() if kind == "fishing" else jigsaw_case()
    key_flush, key_after, click_flush = SETTINGS[setting]
    saved = utils.KEY_FLUSH, utils.KEY_AFTER_SWITCH, utils.CLICK_FLUSH
    run_dir = os.path.join(run_root, f"{kind}-{setting}-{time.strftime('%H%M%S')}")
    os.makedirs(run_dir, exist_ok=True)
    with HiddenDisplay() as disp:
        disp.activate()
        rig = RigSession(case["instance"], disp)
        busy = rig.in_use_elsewhere()
        if busy:
            sys.exit(f"instance busy elsewhere: {busy}")
        t0 = time.time()
        rig.up(case["scenario"])
        up_s = time.time() - t0
        run = BotRun(run_dir, f"{kind}-{setting}")
        for slot, (acc, ov) in enumerate(case["bots"].items()):
            if kind == "jigsaw":
                run.add_jigsaw(rig.clients[acc], slot, ov)
            else:
                run.add_fishing(rig.clients[acc], slot, ov)
        utils.KEY_FLUSH, utils.KEY_AFTER_SWITCH, utils.CLICK_FLUSH = key_flush, key_after, click_flush
        try:
            started = time.time()
            results = run.run(timeout=seconds)
            wall = time.time() - started
        finally:
            utils.KEY_FLUSH, utils.KEY_AFTER_SWITCH, utils.CLICK_FLUSH = saved
        report = run.report()
        with open(os.path.join(run_dir, "report.txt"), "w") as f:
            f.write(report)
        rig.finish()
        rig.close()
    windows = []
    for slot in sorted(results):
        r = results[slot]
        b = r.bot
        resent = [s for _, s in r.statuses if RESEND.search(s)]
        row = {"window": slot + 1, "account": r.account, "stop": r.stop_reason, "resent": len(resent),
               "resent_kinds": sorted({re.sub(r"\d+", "#", s.split("] ", 1)[-1])[:70] for s in resent})}
        if kind == "fishing":
            start_bait = 4 * 200
            row.update(games=r.games, bait_used=start_bait - r.bait, misses=getattr(b, "_misses", 0),
                       ctrl_g_again=sum("CTRL+G again" in s for _, s in r.statuses))
            row["casts_without_game"] = max(0, row["bait_used"] - r.games)
        else:
            row.update(crates=r.crates, boards=r.boards)
        windows.append(row)
    minutes = wall / 60.0
    out = {"kind": kind, "setting": setting, "values": dict(zip(("KEY_FLUSH", "KEY_AFTER_SWITCH", "CLICK_FLUSH"),
                                                                SETTINGS[setting])),
           "seconds": round(wall, 1), "rig_up_s": round(up_s, 1), "windows": windows,
           "thread_errors": len(run.thread_errors), "logged_exceptions": len(run.logged_errors),
           "run_dir": run_dir}
    if kind == "fishing":
        out["games_per_min"] = round(sum(w["games"] for w in windows) / minutes, 2)
        for k in ("misses", "casts_without_game", "ctrl_g_again", "resent"):
            out[k] = sum(w[k] for w in windows)
    else:
        out["crates_per_min"] = round(sum(w["crates"] for w in windows) / minutes, 2)
        out["boards"] = sum(w["boards"] for w in windows)
        out["resent"] = sum(w["resent"] for w in windows)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=("fishing", "jigsaw"))
    ap.add_argument("--seconds", type=float, default=240.0)
    ap.add_argument("--settings", nargs="+", default=["base", "half", "quarter", "zero"], choices=list(SETTINGS))
    ap.add_argument("--warmup", type=float, default=60.0, help="a first run at the base values, not counted "
                                                               "(the first login after a cold VM boot can hang)")
    ap.add_argument("--label", default="rig-timings")
    args = ap.parse_args()
    run_root = os.path.expanduser(f"~/.local/share/fishbot-realclient/timing-sweep/{time.strftime('%Y%m%d_%H%M%S')}")
    if args.warmup > 0:
        print(f"warmup {args.warmup:.0f} s ...", flush=True)
        w = one_run(args.kind, "base", args.warmup, run_root)
        print(f"  warmup: rig up in {w['rig_up_s']} s", flush=True)
    results = []
    for setting in args.settings:
        r = one_run(args.kind, setting, args.seconds, run_root)
        results.append(r)
        if args.kind == "fishing":
            print(f"{setting:8} {r['values']}  games/min {r['games_per_min']:6.2f}  misses {r['misses']:3}  "
                  f"casts without game {r['casts_without_game']:3}  CTRL+G again {r['ctrl_g_again']:3}  "
                  f"resent {r['resent']:3}  errors {r['thread_errors']}/{r['logged_exceptions']}", flush=True)
        else:
            print(f"{setting:8} {r['values']}  crates/min {r['crates_per_min']:6.2f}  boards {r['boards']}  "
                  f"resent {r['resent']:3}  errors {r['thread_errors']}/{r['logged_exceptions']}", flush=True)
        save(f"{args.label}-{args.kind}-{setting}", {"bench": "rig_timings", "results": [r]})
    print("runs in", run_root)


if __name__ == "__main__":
    main()
