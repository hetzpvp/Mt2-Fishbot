"""Summarizes a py-spy raw (collapsed) profile: where each thread spends its
CPU, as self time and inclusive time per function.

    .venv/bin/py-spy record --threads --format raw -r 200 -o prof.txt -- \\
        .venv/bin/python tools/perf/bench_jigsaw.py --windows 2 --seconds 40
    .venv/bin/python tools/perf/stacks.py prof.txt --top 25 [--thread JigsawBot] [--under _await_board]

py-spy samples only threads that are running (not sleeping or waiting), so
the shares are of CPU time, not of wall time.
"""

import argparse
import collections
import re


def parse(path):
    for line in open(path):
        line = line.rstrip("\n")
        if not line:
            continue
        stack, _, count = line.rpartition(" ")
        try:
            n = int(count)
        except ValueError:
            continue
        frames = stack.split(";")
        yield frames[0], frames[1:], n


def short(frame):
    # "func (path/to/file.py:123)" -> "func (file.py)"
    m = re.match(r"(.*?) \((.*?)(?::\d+)?\)$", frame)
    if not m:
        return frame
    func, path = m.groups()
    return f"{func} ({path.rsplit('/', 1)[-1]})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--thread", default="", help="only threads whose name contains this")
    ap.add_argument("--under", default="", help="only stacks through a function whose name contains this")
    args = ap.parse_args()
    threads = collections.Counter()
    self_t = collections.Counter()
    incl = collections.Counter()
    total = 0
    for thread, frames, n in parse(args.path):
        if args.thread and args.thread not in thread:
            continue
        names = [short(f) for f in frames]
        if args.under and not any(args.under in f for f in names):
            continue
        threads[re.sub(r"\s*\(?0x[0-9a-f]+\)?", "", thread)] += n
        total += n
        if names:
            self_t[names[-1]] += n
        for f in set(names):
            incl[f] += n
    print(f"samples: {total}")
    for t, n in threads.most_common(12):
        print(f"  {100 * n / max(total, 1):5.1f}%  {t}")
    print("\nself time:")
    for f, n in self_t.most_common(args.top):
        print(f"  {100 * n / max(total, 1):5.1f}%  {f}")
    print("\ninclusive:")
    for f, n in incl.most_common(args.top):
        print(f"  {100 * n / max(total, 1):5.1f}%  {f}")


if __name__ == "__main__":
    main()
