"""Compares saved bench results (dist/perf/<label>-<bench>.json): median and
spread of the runs per window count, before against after.

    .venv/bin/python tools/perf/compare.py ab-nolend-d0.05-jigsaw ab-lend-d0.05-jigsaw
    .venv/bin/python tools/perf/compare.py base-detect a1-detect
"""

import statistics
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import load  # noqa: E402

THROUGHPUT = {"fishing": ["games_per_min_total", "games_per_min_window", "misses", "timeouts",
                          "misdirected", "clicks_lost", "cpu_pct"],
              "jigsaw": ["crates_per_min_total", "crates_per_min_window", "placed", "discarded", "errors",
                         "pauses", "misdirected", "lost_inputs", "cpu_pct"]}


def by_windows(data):
    out = {}
    for r in data["results"]:
        out.setdefault(r["windows"], []).append(r)
    return out


def fmt(values):
    if not values:
        return "-"
    med = statistics.median(values)
    return f"{med:8.2f} [{min(values):.1f}-{max(values):.1f}]" if len(values) > 1 else f"{med:8.2f}"


def main():
    a, b = load(sys.argv[1]), load(sys.argv[2])
    if a["bench"] == "detect":
        print(f"{'case':58} {'before':>9} {'after':>9} {'x':>6}")
        for name, ra in a["results"].items():
            rb = b["results"].get(name)
            if not rb or not ra.get("stats") or not rb.get("stats"):
                continue
            ma, mb = ra["stats"]["median_ms"], rb["stats"]["median_ms"]
            same = "" if ra["result"] == rb["result"] else "  RESULT CHANGED"
            print(f"{name:58} {ma:9.3f} {mb:9.3f} {ma / mb if mb else float('inf'):6.2f}{same}")
        return
    keys = THROUGHPUT[a["bench"]]
    wa, wb = by_windows(a), by_windows(b)
    for n in sorted(set(wa) | set(wb)):
        print(f"--- {n} window(s): {len(wa.get(n, []))} runs before, {len(wb.get(n, []))} after")
        for k in keys + ["lock busy %"]:
            get = (lambda r: r["lock"]["busy_pct"]) if k == "lock busy %" else (lambda r, k=k: r[k])
            va = [get(r) for r in wa.get(n, [])]
            vb = [get(r) for r in wb.get(n, [])]
            print(f"  {k:24} {fmt(va):>22} {fmt(vb):>22}")


if __name__ == "__main__":
    main()
