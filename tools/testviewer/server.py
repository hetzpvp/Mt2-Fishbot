"""
The test viewer's dashboard: a small HTTP server on localhost (standard
library only) and one page (static/). It reads the run folders the recorder
writes and starts test runs as subprocesses.

    python tools/testviewer [--port 8765]

GET  /                         the page
GET  /api/runs                 recorded runs, newest first
GET  /api/run?stamp=           one run: tests and their results, live workers, process state
GET  /api/test?stamp=&dir=&eo=&fo=   a test's meta / summary, events and frames from byte offsets
GET  /api/latest?stamp=&dir=   the newest frame of each screen of a test (thumbnails)
GET  /api/catalog              every test from the source (catalog.py) + review notes
GET  /api/audit                static + runtime findings over all recorded runs
GET  /api/source?file=         a test module's source
GET  /api/session?path=&name=  a file of a real-client session folder (PNG / text)
GET  /runs/<stamp>/t/<dir>/frames/<file>.jpg
POST /api/launch   {kind: all|unit|tests|step, targets: [...], options: {detail, parallel, real}}
POST /api/control  {stamp, cmd, breaks, windows}   step mode
POST /api/stop     {stamp}
POST /api/review   {nodeid, flag, note}
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

from . import catalog, common

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
REVIEWS = os.path.join(common.TESTS, "test_reviews.json")
REALCLIENT_RUNS = os.path.expanduser("~/.local/share/fishbot-realclient/runs")
REVIEW_FLAGS = ("ok", "questionable", "weak", "broken", "")

_procs: Dict[str, "Runner"] = {}
_procs_lock = threading.Lock()
_reviews_lock = threading.Lock()


# ---------------------------------------------------------------- runs

def run_state(stamp: str) -> Optional[dict]:
    path = common.run_path(stamp)
    if path is None:
        return None
    info = common.read_json(os.path.join(path, "run.json"), {}) or {}
    lines, _ = common.read_jsonl(os.path.join(path, "tests.jsonl"))
    tests: Dict[str, dict] = {}
    order, sessions = [], []
    for ev in lines:
        kind = ev.get("ev")
        if kind == "collected":
            for i in ev.get("ids", []):
                if i not in tests:
                    tests[i] = dict(state="queued", phase=ev.get("phase"), dir=common.test_dir_name(i))
                    order.append(i)
        elif kind == "start":
            t = tests.setdefault(ev["id"], dict(dir=ev.get("dir")))
            if ev["id"] not in order:
                order.append(ev["id"])
            t.update(state="running", started=ev.get("t"), phase=ev.get("phase"), dir=ev.get("dir"))
        elif kind == "report":
            t = tests.setdefault(ev["id"], dict(dir=common.test_dir_name(ev["id"])))
            if ev["id"] not in order:
                order.append(ev["id"])
            t["worker"] = ev.get("w")
            out = ev.get("outcome")
            if ev.get("when") == "call" or out != "passed":
                if out == "failed" and ev.get("when") != "call":
                    out = "error"
                if t.get("outcome") not in ("failed", "error"):
                    t["outcome"] = out
                t["dur"] = ev.get("dur")
                if ev.get("err"):
                    t["err"] = ev["err"][-3000:]
                if ev.get("msg"):
                    t["msg"] = ev["msg"]
            if ev.get("when") == "teardown":
                t["state"] = "done"
                t.setdefault("outcome", "passed")
        elif kind in ("session", "end"):
            sessions.append(ev)
    live = []
    for name in sorted(os.listdir(os.path.join(path, "live"))) if os.path.isdir(os.path.join(path, "live")) else []:
        st = common.read_json(os.path.join(path, "live", name))
        if st:
            live.append(st)
    with _procs_lock:
        proc = _procs.get(stamp)
    code = proc.code if proc else None
    running = proc is not None and proc.running
    if proc is None:
        # Started elsewhere (tools/run_tests.py --viewer): live while some
        # session has not ended and a worker wrote lately
        started = sum(1 for s in sessions if s.get("ev") == "session")
        ended = sum(1 for s in sessions if s.get("ev") == "end")
        running = started > ended and any(time.time() - (s.get("t") or 0) < 30 for s in live)
    if not running:
        for t in tests.values():
            if t.get("state") == "running":         # the run ended in the middle of it (stopped)
                t.update(state="done", outcome=t.get("outcome") or "stopped")
    counts: Dict[str, int] = {}
    for t in tests.values():
        key = t.get("outcome") or t.get("state", "queued")
        counts[key] = counts.get(key, 0) + 1
    log_tail = ""
    try:
        with open(os.path.join(path, "log.txt"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 6000))
            log_tail = f.read().decode("utf-8", "replace")
    except OSError:
        pass
    return dict(run=info, tests=tests, order=order, live=live, running=running, exit=code, counts=counts,
                sessions=sessions, log=log_tail, step_label=proc.current if proc else None)


def test_data(stamp: str, folder: str, eo: int = 0, fo: int = 0) -> Optional[dict]:
    path = common.run_path(stamp)
    if path is None or not re.fullmatch(r"[A-Za-z0-9_.-]+", folder or ""):
        return None
    d = os.path.join(path, "t", folder)
    events, eo2 = common.read_jsonl(os.path.join(d, "events.jsonl"), eo)
    frames, fo2 = common.read_jsonl(os.path.join(d, "frames.jsonl"), fo)
    return dict(meta=common.read_json(os.path.join(d, "meta.json")),
                summary=common.read_json(os.path.join(d, "summary.json")),
                events=events, eo=eo2, frames=frames, fo=fo2, exists=os.path.isdir(d))


def latest_frames(stamp: str, folder: str) -> dict:
    path = common.run_path(stamp)
    if path is None or not re.fullmatch(r"[A-Za-z0-9_.-]+", folder or ""):
        return {}
    out = {}
    try:
        with open(os.path.join(path, "t", folder, "frames.jsonl"), "rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - 16000)
            f.seek(start)
            lines = f.read().splitlines()
            for line in lines[1:] if start else lines:
                try:
                    fr = json.loads(line)
                    out[fr["s"]] = fr
                except (ValueError, KeyError):
                    pass
    except OSError:
        pass
    return out


def history() -> Dict[str, list]:
    """{nodeid: [summary, ...]} over every recorded run, newest run first."""
    out: Dict[str, list] = {}
    for info in common.list_runs():
        path = common.run_path(info["stamp"])
        if not path:
            continue
        tdir = os.path.join(path, "t")
        try:
            names = os.listdir(tdir)
        except OSError:
            continue
        for name in names:
            s = common.read_json(os.path.join(tdir, name, "summary.json"))
            if s and s.get("nodeid"):
                meta = common.read_json(os.path.join(tdir, name, "meta.json")) or {}
                s["started"] = meta.get("started", 0)
                s["stamp"], s["dir"] = info["stamp"], name
                out.setdefault(s["nodeid"], []).append(s)
    return out


def audit() -> dict:
    cat = catalog.scan()
    tests = {t["nodeid"]: t for f in cat["files"] for t in f["tests"]}
    hist = history()
    runtime = catalog.runtime_findings(tests, hist)
    reviews = load_reviews()
    rows = []
    for nodeid, t in tests.items():
        for f in t["findings"]:
            rows.append(dict(nodeid=nodeid, source="static", **f))
    for nodeid, found in runtime.items():
        for f in found:
            rows.append(dict(nodeid=nodeid, source="runtime", **f))
    for nodeid, r in reviews.items():
        if r.get("flag") in ("questionable", "weak", "broken"):
            rows.append(dict(nodeid=nodeid, source="review", sev="high" if r["flag"] == "broken" else "medium",
                             code=f"review-{r['flag']}", text=f"you flagged it {r['flag']}: {r.get('note', '')}"))
    rows.sort(key=lambda r: (catalog.SEVERITY.get(r["sev"], 9), r["nodeid"]))
    recorded = {k: dict(runs=len(v), outcomes=[s.get("outcome") for s in v[:10]]) for k, v in hist.items()}
    return dict(findings=rows, recorded=recorded, tests=len(tests))


# ---------------------------------------------------------------- reviews

def load_reviews() -> dict:
    return common.read_json(REVIEWS, {}) or {}


def save_review(nodeid: str, flag: str, note: str) -> dict:
    if flag not in REVIEW_FLAGS:
        raise ValueError(f"flag must be one of {REVIEW_FLAGS}")
    with _reviews_lock:
        data = load_reviews()
        if not flag and not note.strip():
            data.pop(nodeid, None)
        else:
            data[nodeid] = dict(flag=flag, note=note.strip(), date=time.strftime("%Y-%m-%d"))
        common.write_json(REVIEWS, dict(sorted(data.items())))
    return data


# ---------------------------------------------------------------- launching

def _python() -> str:
    venv = os.path.join(common.ROOT, ".venv", "bin", "python")
    return venv if os.path.exists(venv) else sys.executable


class Runner:
    """The processes of one run, one after another (unit tests, then each
    real-client instance). ``code``: 0 when every step passed (or had nothing
    to run), else the first failing step's exit code."""

    def __init__(self, run_dir: str, steps):
        self.run_dir, self.steps = run_dir, steps
        self.proc: Optional[subprocess.Popen] = None
        self.code: Optional[int] = None
        self.stopped = False
        self.done = False
        self.current = None
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def running(self) -> bool:
        return not self.done

    def _run(self) -> None:
        worst = None
        with open(os.path.join(self.run_dir, "log.txt"), "ab") as log:
            for label, cmd, env in self.steps:
                if self.stopped:
                    break
                self.current = label
                log.write(f"\n===== {label} =====\n$ {' '.join(cmd)}\n".encode())
                log.flush()
                try:
                    self.proc = subprocess.Popen(cmd, cwd=common.ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                                 stdin=subprocess.DEVNULL, start_new_session=True)
                    c = self.proc.wait()
                except OSError as e:
                    log.write(f"could not start: {e}\n".encode())
                    c = 1
                if c not in (0, 5) and worst in (None, 0, 5):
                    worst = c
                elif worst is None:
                    worst = c
        self.code = (worst if worst is not None else 0) if not self.stopped else -15
        self.current = None
        self.done = True

    def stop(self) -> bool:
        if self.done:
            return False
        self.stopped = True
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            return False

        def reap():
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        threading.Thread(target=reap, daemon=True).start()
        return True


def _instances() -> Dict[str, str]:
    """{real-client test file: its server instance}"""
    return {f["file"]: f.get("instance") or "real" for f in catalog.scan()["files"]
            if f["file"].startswith("tests/realclient/")}


UNIT_ALL = ["tests", "--ignore=tests/os_layer", "--ignore=tests/realclient"]


def launch(kind: str, targets=None, options=None) -> str:
    """Starts a run. ``kind``: tests (the given test ids / files), step (one
    test, held step by step), unit (all unit tests), real (all real-client
    tests), all (both). options: mode "sequential" (default: one test at a
    time, the dashboard follows it) or "parallel" (8 workers); detail."""
    targets = [t for t in (targets or []) if isinstance(t, str) and t.strip()]
    options = options or {}
    for t in targets:
        if not re.fullmatch(r"tests/[A-Za-z0-9_./-]+\.py(::[A-Za-z0-9_\[\]\-.:, ]+)?", t) or ".." in t:
            raise ValueError(f"not a test: {t}")
    parallel = options.get("mode") == "parallel" and kind != "step"
    base = dict(os.environ)
    base[common.ENV_RUN] = ""                      # set below
    base["FISHBOT_TESTVIEWER_FPS"] = "1" if parallel else "3"
    if options.get("detail"):
        base[common.ENV_DETAIL] = "1"
    py = _python()
    instances = _instances()
    unit, real = [], {}
    if kind in ("unit", "all"):
        unit = list(UNIT_ALL)
    if kind in ("real", "all"):
        for f, inst in instances.items():
            real.setdefault(inst, []).append(f)
    if kind in ("tests", "step"):
        if not targets:
            raise ValueError("nothing selected")
        for t in targets:
            if t.startswith("tests/realclient/"):
                inst = instances.get(t.split("::")[0])
                if inst is None:
                    raise ValueError(f"not a real-client test module: {t}")
                real.setdefault(inst, []).append(t)
            else:
                unit.append(t)
    if kind == "step":
        if len(targets) != 1 or "::" not in targets[0]:
            raise ValueError("step mode runs one test")
        if real:
            raise ValueError("real-client tests can't be stepped live (the game server keeps running): "
                             "run them, then step through the recording")
        base[common.ENV_STEP] = "1"
    if not unit and not real:
        raise ValueError(f"unknown launch kind {kind!r}" if kind not in ("tests", "step", "unit", "real", "all")
                         else "nothing to run")
    steps = []
    if unit:
        cmd = [py, "-m", "pytest", "-rs", *unit]
        if parallel:
            cmd += ["-n", str(int(options.get("workers") or 8)), "--dist", "worksteal"]
        steps.append(("unit tests", cmd, dict(base, **{common.ENV_PHASE: "unit"})))
    stamp_rc = time.strftime("%Y%m%d_%H%M%S")
    for inst, files in real.items():
        # one process per server instance, one after another (see tests/realclient/conftest.py)
        steps.append((f"real-client tests ({inst})", [py, "-m", "pytest", "-rs", *files],
                      dict(base, **{common.ENV_PHASE: inst, "FISHBOT_REALCLIENT": "1",
                                    "FISHBOT_REALCLIENT_STAMP": stamp_rc})))
    if options.get("label"):
        label = str(options["label"])[:120]
    elif kind in ("unit", "real", "all"):
        label = {"unit": "all unit tests", "real": "all real-client tests", "all": "everything"}[kind]
    else:
        label = targets[0] if len(targets) == 1 else f"{len(targets)} tests"
    label = ("step: " if kind == "step" else "") + label + (" (parallel)" if parallel else "")
    run_dir = common.new_run(label, [c[1] for c in steps], step=kind == "step", kind=kind, targets=targets,
                             detail=bool(options.get("detail")), mode="parallel" if parallel else "sequential")
    for _label, _cmd, env in steps:
        env[common.ENV_RUN] = run_dir
    stamp = os.path.basename(run_dir)
    if kind == "step":
        common.write_json(os.path.join(run_dir, "control.json"), dict(seq=0, cmd="pause"))
    with _procs_lock:
        _procs[stamp] = Runner(run_dir, steps)
    return stamp


def control(stamp: str, body: dict) -> dict:
    path = common.run_path(stamp)
    if path is None:
        raise ValueError("no such run")
    cpath = os.path.join(path, "control.json")
    old = common.read_json(cpath, {}) or {}
    c = dict(seq=int(old.get("seq", 0)) + 1, cmd=body.get("cmd"), t=time.time())
    if isinstance(body.get("breaks"), dict):
        c["breaks"] = {k: bool(v) for k, v in body["breaks"].items() if k in ("lines", "moves", "clicks", "keys")}
    if "windows" in body:
        w = body.get("windows")
        c["windows"] = [x for x in w if isinstance(x, str)] if isinstance(w, list) else None
    common.write_json(cpath, c)
    return c


def stop(stamp: str) -> bool:
    with _procs_lock:
        runner = _procs.get(stamp)
    if runner is None or runner.done:
        return False
    if common.run_path(stamp):
        try:
            control(stamp, {"cmd": "stop"})       # let a held step run go before it is ended
        except (OSError, ValueError):
            pass
    return runner.stop()


def stream(handler, stamp: str, folder: str) -> None:
    """MJPEG of a running test's live picture (t/<test>/live.jpg). While the
    stream is open the recorder draws that picture (t/<test>/watch)."""
    run = common.run_path(stamp)
    if run is None or not re.fullmatch(r"[A-Za-z0-9_.-]+", folder or ""):
        handler._json({"error": "no such test"}, 404)
        return
    d = os.path.join(run, "t", folder)
    live, watch, summary = (os.path.join(d, n) for n in ("live.jpg", "watch", "summary.json"))
    handler.send_response(200)
    handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.end_headers()
    last, touched, quiet_since, start = None, 0.0, time.time(), time.time()
    try:
        while time.time() - start < 3600:
            now = time.time()
            if now - touched > 0.5:
                touched = now
                try:
                    with open(watch, "w") as f:
                        f.write(str(now))
                except OSError:
                    pass
            try:
                st = os.stat(live)
                key = (st.st_mtime_ns, st.st_size)
            except OSError:
                key = None
            if key is not None and key != last:
                try:
                    with open(live, "rb") as f:
                        data = f.read()
                except OSError:
                    data = b""
                if data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9":
                    last = key
                    quiet_since = now
                    handler.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                        + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                    handler.wfile.flush()
            elif os.path.exists(summary) and now - quiet_since > 3.0:
                break                              # the test is over
            time.sleep(0.02)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "fishbot-testviewer"

    def log_message(self, fmt, *args):     # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str, cache: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, default=str).encode(), "application/json")

    def _file(self, path: str, cache: bool = False) -> None:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            self._json({"error": "not found"}, 404)
            return
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, data, ctype, cache)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        try:
            if p in ("/", "/index.html"):
                return self._file(os.path.join(STATIC, "index.html"))
            if p.startswith("/static/"):
                name = p[len("/static/"):]
                if re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                    return self._file(os.path.join(STATIC, name))
            m = re.fullmatch(r"/runs/([0-9_]+)/t/([A-Za-z0-9_.-]+)/frames/([0-9A-Za-z_]+\.jpg)", p)
            if m:
                run = common.run_path(m.group(1))
                if run:
                    return self._file(os.path.join(run, "t", m.group(2), "frames", m.group(3)), cache=True)
            if p == "/api/runs":
                return self._json(common.list_runs())
            if p == "/api/run":
                st = run_state(q.get("stamp", ""))
                return self._json(st) if st else self._json({"error": "no such run"}, 404)
            if p == "/api/test":
                data = test_data(q.get("stamp", ""), q.get("dir", ""), int(q.get("eo", 0)), int(q.get("fo", 0)))
                return self._json(data) if data else self._json({"error": "no such test"}, 404)
            if p == "/api/stream":
                return stream(self, q.get("stamp", ""), q.get("dir", ""))
            if p == "/api/latest":
                return self._json(latest_frames(q.get("stamp", ""), q.get("dir", "")))
            if p == "/api/catalog":
                return self._json(dict(catalog.scan(), reviews=load_reviews()))
            if p == "/api/audit":
                return self._json(audit())
            if p == "/api/source":
                f = q.get("file", "")
                if re.fullmatch(r"tests/[A-Za-z0-9_/]+\.py", f) and ".." not in f:
                    return self._file(os.path.join(common.ROOT, f))
            if p == "/api/session":
                folder = os.path.realpath(q.get("path", ""))
                if folder.startswith(os.path.realpath(REALCLIENT_RUNS) + os.sep):
                    name = q.get("name")
                    if not name:
                        files = []
                        for root, _dirs, names in os.walk(folder):
                            for n in sorted(names):
                                rel = os.path.relpath(os.path.join(root, n), folder)
                                files.append(dict(name=rel, size=os.path.getsize(os.path.join(root, n))))
                        return self._json(files[:400])
                    full = os.path.realpath(os.path.join(folder, name))
                    if full.startswith(folder + os.sep):
                        return self._file(full)
            return self._json({"error": "not found"}, 404)
        except Exception as e:      # a bad request must not take the server down
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if u.path == "/api/launch":
                return self._json(dict(stamp=launch(body.get("kind"), body.get("targets"), body.get("options"))))
            if u.path == "/api/control":
                return self._json(control(body.get("stamp", ""), body))
            if u.path == "/api/stop":
                return self._json(dict(stopped=stop(body.get("stamp", ""))))
            if u.path == "/api/review":
                return self._json(save_review(body.get("nodeid", ""), body.get("flag", ""), body.get("note", "")))
            return self._json({"error": "not found"}, 404)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def serve(port: int = 8765, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Fishbot test viewer (dashboard)")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    httpd = serve(args.port)
    print(f"Test viewer on http://127.0.0.1:{args.port}  (runs in {common.runs_root()})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for stamp in list(_procs):
            stop(stamp)
    return 0
