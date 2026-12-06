"""
One real-client test session: bring a scenario's clients up on the hidden
display, run the bots, close the clients and read the final DB state
(``run_session`` -> ``Outcome``). Used by tests/realclient.
"""

import json
import os
import time

import pytest

RUNS = os.path.expanduser("~/.local/share/fishbot-realclient/runs")

# Item vnums on the test servers
WORM, PASTE, MINNOW = 27801, 27800, 27802
ZANDER = 27803                      # a fish: one slot, does not stack
NORMAL_CRATE, SPECIAL_CRATE = 25106, 25107
GOLDEN_FISH_CHEST_M = 83002         # jigsaw reward (local server)

# The dialog Yes button of the stock 800x600 client (Open this box? / Place
# the piece here? / Discard...?). Measured on the real client.
CONFIRM_800x600 = [360, 326]

# Spots on the Yongan bridge 6 m apart (x in cm): every character faces the
# water and stands out of the middle of the others' screens. On one spot the
# other characters' name tags and bite bubbles sit where a character's own
# bubble appears.
SPOTS = [485001, 485001 - 600, 485001 + 600, 485001 + 1200]


def spot(i: int) -> dict:
    return {"map_index": 1, "x": SPOTS[i], "y": 962098}


def worms(n: int, keys=(1, 2, 3, 4)) -> list:
    return [{"vnum": WORM, "count": n, "hotkey": k} for k in keys]
_STAMP = os.environ.get("FISHBOT_REALCLIENT_STAMP") or time.strftime("%Y%m%d_%H%M%S")

# Chaos runs (tests/realclient/test_chaos_*.py): one seed per test run, from
# FISHBOT_CHAOS_SEED (to repeat a run) or new every run (every run differs).
# It drives the clients' random choices (late windows, stalls, foreign
# dialogs, ...); the server's refusals and the network's lag spikes are
# random on their own, so a repeat is close, not identical.
CHAOS_SEED = int(os.environ.get("FISHBOT_CHAOS_SEED") or (int(time.time() * 1000) % 1_000_000))


def module_seed(name: str) -> int:
    h = 0
    for c in name:
        h = (h * 131 + ord(c)) % 1_000_003
    return (CHAOS_SEED * 7919 + h) % 2_000_000_000


def run_dir(name: str) -> str:
    d = os.path.join(RUNS, _STAMP, name)
    os.makedirs(d, exist_ok=True)
    return d


class Outcome:
    """What one module's session produced: per account the bot result and
    the character's final state, plus where the files are."""

    def __init__(self, folder, results, final, applied, error=None, thread_errors=(), logged_errors=(),
                 chaos=None, net_spikes=(), seed=None):
        self.folder = folder
        self.chaos = chaos or {}                    # {account: [chaos events of that client]}
        self.net_spikes = list(net_spikes)          # lag spikes of the network profile
        self.seed = seed
        self.thread_errors = list(thread_errors)    # uncaught exceptions in any thread
        self.logged_errors = list(logged_errors)    # exceptions the bots caught (diag.exc)
        self.results = results          # {account: BotResult}
        self.final = final              # {account: inspect character}
        self.applied = applied          # {account: what the rig put in}
        self.error = error

    def bot(self, account):
        if self.error:
            pytest.fail(f"session failed: {self.error}\nfiles: {self.folder}")
        return self.results[account]

    def char(self, account):
        if self.error:
            pytest.fail(f"session failed: {self.error}\nfiles: {self.folder}")
        return self.final[account]

    def total(self, account, vnum) -> int:
        return int(self.char(account).get("totals", {}).get(str(vnum), 0))

    def events(self, account, kind=None) -> list:
        evs = self.chaos.get(account, [])
        return [e for e in evs if kind is None or e.get("ev") == kind]

    def where(self, account) -> str:
        r = self.results.get(account)
        seed = f"\nchaos seed {self.seed} (FISHBOT_CHAOS_SEED={CHAOS_SEED} repeats the run)" if self.seed is not None else ""
        return f"\n--- bot on {account}:\n{r.log() if r else '(no bot)'}\nfiles: {self.folder}{seed}"


def run_session(rig_session, name, scenario, bots, timeout, until=None, during=None,
                after_up=None) -> Outcome:
    """Brings the scenario's clients up, runs one bot per entry of ``bots``
    ({account: ("fishing"|"jigsaw", overrides, extra)}) until they stop or
    ``timeout``, then closes the clients and reads the final DB state."""
    from botrun import BotRun
    folder = run_dir(name)
    results, final, applied = {}, {}, {}
    chaotic = is_chaotic(scenario)
    if chaotic and scenario.get("chaos_seed") is None:
        scenario = dict(scenario, chaos_seed=module_seed(name))
    started = time.time()
    try:
        res = rig_session.up(scenario)
        applied = {a["account"]: a for a in res.get("applied") or []}
        for acc in rig_session.clients:
            rig_session.screenshot(acc, os.path.join(folder, f"start_{acc}.png"))
        if after_up:
            after_up(rig_session)
        run = BotRun(folder, name)
        slots = {}
        for slot, (acc, (kind, overrides, extra)) in enumerate(bots.items()):
            slots[slot] = acc
            if kind == "jigsaw":
                run.add_jigsaw(rig_session.clients[acc], slot, overrides)
            else:
                run.add_fishing(rig_session.clients[acc], slot, overrides, **(extra or {}))
        by_slot = run.run(timeout=timeout,
                          until=(lambda r: until({slots[s]: v for s, v in r.items()})) if until else None,
                          during=(lambda t, r: during(rig_session, t, {slots[s]: v for s, v in r.items()}))
                          if during else None)
        results = {slots[s]: r for s, r in by_slot.items()}
        for acc in list(rig_session.clients):
            rig_session.screenshot(acc, os.path.join(folder, f"end_{acc}.png"))
        try:
            # what each client itself believes at the end (jigsaw_state: a
            # piece held while none is drawn blocks every crate click)
            with open(os.path.join(folder, "end_ui.json"), "w") as f:
                json.dump(rig_session.ui(report=True), f, indent=1)
        except Exception as e:
            print(f"end ui report failed: {e}")
        with open(os.path.join(folder, "bots.txt"), "w") as f:
            f.write(run.report())
        spikes = rig_session.net_log(started) if chaotic else []
        final = rig_session.finish({a: x.get("pid") for a, x in applied.items()})
        with open(os.path.join(folder, "final.json"), "w") as f:
            json.dump({"applied": applied, "final": final}, f, indent=1)
        chaos = {}
        if chaotic:
            chaos = {acc: rig_session.chaos_log(acc) for acc in applied}
            _write_chaos_files(folder, name, scenario, chaos, spikes, results, final, applied)
        return Outcome(folder, results, final, applied,
                       thread_errors=run.thread_errors, logged_errors=run.logged_errors,
                       chaos=chaos, net_spikes=spikes, seed=scenario.get("chaos_seed"))
    except Exception as e:
        _keep_client_logs(rig_session, folder)
        try:
            rig_session.finish()
        except Exception:
            pass
        return Outcome(folder, results, final, applied, error=f"{type(e).__name__}: {e}")


def _keep_client_logs(rig_session, folder):
    """A failed session: the clients' supervisor logs and the pictures of
    clients stuck before the game (the rig's next run overwrites them)."""
    import glob
    import shutil
    try:
        from rig import testrig
        run = testrig().Rig(rig_session.instance).run_dir
        for path in glob.glob(str(run / "*.log")) + glob.glob(str(run / "*.stuck*.png")):
            shutil.copy(path, os.path.join(folder, "client_" + os.path.basename(path)))
    except Exception as e:
        print(f"keeping the client logs failed: {e}")


def is_chaotic(scenario: dict) -> bool:
    """Network lag, server chaos flags or client chaos in the scenario."""
    if scenario.get("network") or (scenario.get("server") or {}).get("chaos"):
        return True
    if (scenario.get("defaults") or {}).get("chaos"):
        return True
    return any(isinstance(c, dict) and c.get("chaos") for c in scenario.get("clients") or [])


def _write_chaos_files(folder, name, scenario, chaos, spikes, results, final, applied):
    """Per client chaos log + one summary line per client in the run's
    chaos_summary.jsonl (compare rounds and seeds)."""
    for acc, evs in chaos.items():
        with open(os.path.join(folder, f"chaos_{acc}.jsonl"), "w") as f:
            for e in evs:
                f.write(json.dumps(e) + "\n")
    with open(os.path.join(folder, "chaos.json"), "w") as f:
        json.dump({"seed": scenario.get("chaos_seed"), "run_seed": CHAOS_SEED,
                   "network": scenario.get("network"), "server": scenario.get("server"),
                   "net_spikes": spikes}, f, indent=1)
    summary = os.path.join(RUNS, _STAMP, "chaos_summary.jsonl")
    with open(summary, "a") as f:
        for acc, r in results.items():
            counts = {}
            for e in chaos.get(acc, []):
                counts[e.get("ev")] = counts.get(e.get("ev"), 0) + 1
            span = (r.statuses[-1][0] - r.statuses[0][0]) if len(r.statuses) > 1 else 0
            f.write(json.dumps({"module": name, "account": acc, "seed": scenario.get("chaos_seed"),
                                "kind": r.kind, "games": r.games, "crates": r.crates, "boards": r.boards,
                                "stop": r.stop_reason, "paused": r.paused, "seconds": round(span),
                                "events": counts, "spikes": len(spikes)}) + "\n")
