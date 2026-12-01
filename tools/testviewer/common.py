"""
Shared bits of the test viewer: where runs live, how a run folder is laid
out, and small file helpers that several processes can use at once.

    runs/<stamp>/
        run.json                what started the run (label, command, step mode)
        tests.jsonl             pytest's view: collected / start / report / end lines
        control.json            step mode: commands from the dashboard
        live/<worker>-<pid>.json  what each test process is doing right now
        log.txt                 output of a run started from the dashboard
        t/<test>/               one folder per test (see probe.py):
            meta.json, events.jsonl, frames.jsonl, frames/*.jpg, summary.json
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from typing import List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TESTS = os.path.join(ROOT, "tests")

ENV_RUN = "FISHBOT_TESTVIEWER_RUN"          # run folder: the viewer is on in this process
ENV_STEP = "FISHBOT_TESTVIEWER_STEP"        # "1": step mode (frozen clock, pauses)
ENV_DETAIL = "FISHBOT_TESTVIEWER_DETAIL"    # "1": the bot's diagnostic lines go to the timeline
ENV_PHASE = "FISHBOT_TESTVIEWER_PHASE"      # label of this pytest process (unit, fish, classic, ...)

KEEP_RUNS = 10


def runs_root() -> str:
    return os.environ.get("FISHBOT_TESTVIEWER_HOME") or os.path.expanduser(
        "~/.local/share/fishbot-testviewer/runs")


def new_run(label: str, command: Optional[List[str]] = None, step: bool = False, **extra) -> str:
    """Creates a run folder and returns it. Old runs beyond KEEP_RUNS go."""
    root = runs_root()
    os.makedirs(root, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path, n = os.path.join(root, stamp), 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(root, f"{stamp}_{n}")
    os.makedirs(os.path.join(path, "t"))
    os.makedirs(os.path.join(path, "live"))
    write_json(os.path.join(path, "run.json"), dict(
        stamp=os.path.basename(path), label=label, command=command, step=step, started=time.time(), **extra))
    prune(root)
    return path


def prune(root: Optional[str] = None, keep: int = KEEP_RUNS) -> None:
    root = root or runs_root()
    try:
        names = sorted((n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n))), reverse=True)
    except OSError:
        return
    for name in names[keep:]:
        shutil.rmtree(os.path.join(root, name), ignore_errors=True)


def list_runs() -> List[dict]:
    root = runs_root()
    out = []
    try:
        names = sorted(os.listdir(root), reverse=True)
    except OSError:
        return out
    for name in names:
        info = read_json(os.path.join(root, name, "run.json"))
        if info is not None:
            info.setdefault("stamp", name)
            out.append(info)
    return out


def run_path(stamp: str) -> Optional[str]:
    """The folder of run ``stamp``, or None (also for anything that is not a
    plain run name)."""
    if not re.fullmatch(r"[0-9_]+", stamp or ""):
        return None
    path = os.path.join(runs_root(), stamp)
    return path if os.path.isdir(path) else None


def test_dir_name(nodeid: str) -> str:
    """Folder name of a test: readable, unique, safe on every file system."""
    tail = nodeid.split("/")[-1]
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", tail).strip("_")[:90]
    return f"{safe}_{hashlib.sha1(nodeid.encode()).hexdigest()[:8]}"


def append_jsonl(path: str, obj: dict) -> None:
    """One line, one write: lines from several processes don't interleave."""
    data = (json.dumps(obj, separators=(",", ":"), default=str) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def read_jsonl(path: str, offset: int = 0) -> Tuple[List[dict], int]:
    """The complete lines from byte ``offset`` on, and the offset after them."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    out = []
    for line in data[:end].splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out, offset + end


def write_json(path: str, obj) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, default=str)
    os.replace(tmp, path)


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default
