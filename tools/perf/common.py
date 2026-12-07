"""Shared helpers for the performance benches in tools/perf.

Nothing here touches the desktop: the benches drive the bots against the
simulated games (tools/minigame_sim, tests/test_jigsaw_sim) or time single
functions on the recorded fixtures.

    CpuMeter      process CPU and per-thread CPU (Linux /proc) over a run
    lock_summary  the shared input lock's wait/hold statistics (utils.input_lock)
    save / load   results as JSON in dist/perf/<label>.json
    timeit        median / p95 of a callable, warmup excluded
"""

import json
import math
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DIR = os.path.join(ROOT, "dist", "perf")


def setup_paths() -> None:
    for p in (os.path.join(ROOT, "tests"), os.path.join(ROOT, "tools"), os.path.join(ROOT, "src")):
        if p not in sys.path:
            sys.path.insert(0, p)


def quantile(values, q):
    """Nearest-rank quantile (index ceil(q * n) - 1 on the sorted values)."""
    if not values:
        return float("nan")
    s = sorted(values)
    return s[max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))]


def _thread_ticks():
    """{native thread id: CPU seconds} from /proc (Linux); {} elsewhere."""
    out = {}
    base = "/proc/self/task"
    if not os.path.isdir(base):
        return out
    hz = os.sysconf("SC_CLK_TCK")
    for tid in os.listdir(base):
        try:
            with open(os.path.join(base, tid, "stat")) as f:
                fields = f.read().rsplit(")", 1)[1].split()
            out[int(tid)] = (int(fields[11]) + int(fields[12])) / hz   # utime + stime
        except (OSError, IndexError, ValueError):
            continue
    return out


class CpuMeter:
    """CPU used between start() and stop(): the whole process and each
    thread by name (threads named after the bots, see name_threads)."""

    def __init__(self):
        self.names = {}

    def start(self):
        self.t0 = time.perf_counter()
        self.p0 = time.process_time()
        self.ticks0 = _thread_ticks()
        self.last = dict(self.ticks0)
        self._polled = 0.0
        return self

    def poll(self, every: float = 0.5):
        """Call while the threads run (cheap when called often): keeps each
        thread's latest CPU time, since a thread that ends leaves /proc."""
        now = time.perf_counter()
        if now - self._polled < every:
            return
        self._polled = now
        self.sample_names()
        self.last.update(_thread_ticks())

    def sample_names(self):
        """Call while the threads run: remembers which native id is which thread."""
        for t in threading.enumerate():
            if t.native_id is not None:
                self.names[t.native_id] = t.name

    def stop(self):
        self.sample_names()
        wall = time.perf_counter() - self.t0
        cpu = time.process_time() - self.p0
        ticks = dict(self.last)
        ticks.update(_thread_ticks())
        per = {}
        for tid, sec in ticks.items():
            used = sec - self.ticks0.get(tid, 0.0)
            name = self.names.get(tid, f"tid{tid}")
            per[name] = per.get(name, 0.0) + used
        # threads that ended before stop() are only in the process total
        return {"wall_s": wall, "cpu_s": cpu, "cpu_pct": 100.0 * cpu / max(wall, 1e-9),
                "threads": {k: round(v, 3) for k, v in sorted(per.items()) if v > 0.005}}


def lock_summary(stats: dict) -> dict:
    waits = stats.get("waits", [])
    holds = stats.get("holds", [])
    return {"busy_pct": 100.0 * stats["busy"], "acquires": stats["acquires"],
            "wait_s": round(stats["wait_s"], 3), "hold_s": round(stats["hold_s"], 3),
            "wait_p50_ms": 1000 * quantile(waits, 0.5) if waits else 0.0,
            "wait_p95_ms": 1000 * quantile(waits, 0.95) if waits else 0.0,
            "wait_max_ms": 1000 * max(waits) if waits else 0.0,
            "hold_p50_ms": 1000 * quantile(holds, 0.5) if holds else 0.0,
            "hold_p95_ms": 1000 * quantile(holds, 0.95) if holds else 0.0}


def timeit(fn, n=30, warmup=3, min_time=0.0):
    """Median / p95 / mean in ms of ``fn()``; at least ``n`` calls and ``min_time`` s."""
    for _ in range(warmup):
        fn()
    samples = []
    t_end = time.perf_counter() + min_time
    while len(samples) < n or time.perf_counter() < t_end:
        t = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t) * 1000)
    return {"median_ms": round(quantile(samples, 0.5), 4), "p95_ms": round(quantile(samples, 0.95), 4),
            "mean_ms": round(sum(samples) / len(samples), 4), "n": len(samples)}


def save(label: str, data: dict) -> str:
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"{label}.json")
    data = dict(data, label=label, saved=time.strftime("%Y-%m-%d %H:%M:%S"))
    try:
        import subprocess
        data["git"] = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                                     capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", ROOT, "status", "--porcelain", "src"],
                               capture_output=True, text=True).stdout
        data["src_dirty"] = bool(dirty.strip())
    except Exception:
        pass
    with open(path, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    return path


def load(path: str) -> dict:
    if not os.path.exists(path):
        path = os.path.join(OUT_DIR, path if path.endswith(".json") else path + ".json")
    with open(path) as f:
        return json.load(f)


class LockSites:
    """Bench-only: wraps utils.input_lock so each hold is booked to the code
    that took it (the first frames outside utils.py / contextlib), with its
    wait and hold times. install() before the run, report() after."""

    def __init__(self, lock):
        self.lock = lock
        self.rows = {}          # site -> [count, wait_s, hold_s, max_hold_s]
        self._mine = {}         # thread id -> (site, taken_at)

    @staticmethod
    def _site(depth=2):
        f = sys._getframe(2)
        out = []
        while f is not None and len(out) < depth:
            name = f.f_code.co_filename
            if not name.endswith(("utils.py", "contextlib.py", "common.py")):
                out.append(f"{f.f_code.co_name}:{f.f_lineno}")
            f = f.f_back
        return " < ".join(out)

    def install(self):
        lock = self.lock
        if not hasattr(lock, "_bench_orig"):
            lock._bench_orig = (lock.acquire, lock.release)
        acquire, release = lock._bench_orig

        def wrapped_acquire(priority=lock.NORMAL):
            site = self._site()
            t = time.perf_counter()
            ok = acquire(priority)
            now = time.perf_counter()
            self._mine[threading.get_ident()] = (site, now)
            row = self.rows.setdefault(site, [0, 0.0, 0.0, 0.0])
            row[0] += 1
            row[1] += now - t
            return ok

        def wrapped_release(long_hold=None):
            entry = self._mine.pop(threading.get_ident(), None)
            if entry is not None:
                held = time.perf_counter() - entry[1]
                row = self.rows.setdefault(entry[0], [0, 0.0, 0.0, 0.0])
                row[2] += held
                row[3] = max(row[3], held)
            return release(long_hold) if long_hold is not None else release()

        lock.acquire, lock.release = wrapped_acquire, wrapped_release
        return self

    def reset(self):
        self.rows.clear()

    def report(self, top=15):
        rows = sorted(self.rows.items(), key=lambda kv: -kv[1][2])
        return [{"site": s, "count": c, "wait_s": round(w, 2), "hold_s": round(h, 2),
                 "hold_avg_ms": round(1000 * h / max(c, 1), 1), "hold_max_ms": round(1000 * m, 1)}
                for s, (c, w, h, m) in rows[:top]]
