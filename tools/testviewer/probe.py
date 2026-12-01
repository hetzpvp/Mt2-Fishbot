"""
The test viewer's recorder, inside a pytest process.

Loaded only when the viewer is on (tests/conftest.py, FISHBOT_TESTVIEWER_RUN).
It changes nothing in src/: it wraps a few classes from outside and writes
what one test does into the test's folder of the run (see common.py):

- every input the bots send (Humanizer: move, click, button, key), with the
  window it went to and the position inside that window;
- the bots' screens: the picture a simulated game (FishingGame, JigsawGame,
  the stub screens) last rendered for its bot, the rectangle the bot grabbed,
  and real clients' windows (registered by tools/realclient/botrun.py);
- the bots' status lines, the fishing sim's game events, fixture images the
  test loads, every unittest assertion (pass / fail and the values) and every
  line of the test module that runs (bare ``assert`` statements included);
- step mode: a pause before bot inputs and test lines, commanded from the
  dashboard through control.json, with a clock that stands still while
  paused, so neither the simulated games nor the bots' timeouts see the pause.

Frames are encoded on a thread of their own: a bot never waits for a JPEG.
"""

from __future__ import annotations

import ast
import collections
import functools
import json
import linecache
import os
import queue
import re
import sys
import threading
import time
import unittest
from typing import Optional

from . import common

_real_time = time.time
_real_perf = time.perf_counter
_real_mono = time.monotonic
_real_sleep = time.sleep

FRAME_WIDTH = 480           # px: frames are stored at most this wide
JPEG_QUALITY = 70
# s between stored frames of a screen that changed (FISHBOT_TESTVIEWER_FPS:
# stored frames per second; runs one test at a time store more)
SAMPLE_EVERY = 1.0 / max(0.2, float(os.environ.get("FISHBOT_TESTVIEWER_FPS") or 1))
LIVE_FPS = 20               # live picture while the dashboard watches the test
LIVE_WINDOW_FPS = 10        # ... real clients' windows (each read costs ~7 ms over X11)
LIVE_TILE = {1: 800, 2: 480, 3: 400}   # tile width by number of columns
MAX_EVENTS = 20000          # per test; past that only counts
MAX_FRAMES = 3000           # per test
MAX_LINE_EVENTS = 1500      # "line" events of the test function per test
MAX_ASSERT_EVENTS = 1500    # stored assertion events per test (all are counted; failures always stored)
LIVE_EVERY = 0.25           # s between live/<worker>.json updates
MONITOR_TOOL = 4            # sys.monitoring tool id (0-2 and 5 are taken by convention)

RECORDER: Optional["Recorder"] = None
_tls = threading.local()
_WTAG = re.compile(r"^W\d+$")


def active() -> bool:
    return RECORDER is not None


# ---------------------------------------------------------------- clock

class FrozenClock:
    """time.time / perf_counter / monotonic minus the time spent paused;
    time.sleep waits out a pause. Installed in step mode only."""

    def __init__(self):
        self._state = (0.0, None)            # (paused seconds so far, paused since)
        self._lock = threading.Lock()
        self.running = threading.Event()
        self.running.set()

    def offset(self) -> float:
        total, since = self._state
        return total + (_real_mono() - since if since is not None else 0.0)

    @property
    def paused(self) -> bool:
        return self._state[1] is not None

    def pause(self) -> None:
        with self._lock:
            total, since = self._state
            if since is None:
                self._state = (total, _real_mono())
                self.running.clear()

    def resume(self) -> None:
        with self._lock:
            total, since = self._state
            if since is not None:
                self._state = (total + _real_mono() - since, None)
                self.running.set()

    def time(self) -> float:
        return _real_time() - self.offset()

    def perf_counter(self) -> float:
        return _real_perf() - self.offset()

    def monotonic(self) -> float:
        return _real_mono() - self.offset()

    def sleep(self, seconds) -> None:
        if seconds is None or seconds <= 0:
            self.running.wait()
            _real_sleep(0)
            return
        target = self.monotonic() + seconds
        while True:
            self.running.wait()
            rest = target - self.monotonic()
            if rest <= 0:
                return
            _real_sleep(min(rest, 0.05))

    def install(self) -> None:
        time.time = self.time
        time.perf_counter = self.perf_counter
        time.monotonic = self.monotonic
        time.sleep = self.sleep


# ---------------------------------------------------------------- helpers

def _short(v, limit: int = 70) -> str:
    try:
        shape = getattr(v, "shape", None)
        if shape is not None and hasattr(v, "dtype"):
            return f"array{tuple(shape)} {v.dtype}"
        text = repr(v)
    except Exception:
        text = f"<{type(v).__name__}>"
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _rel(path: str) -> str:
    try:
        return os.path.relpath(path, common.ROOT)
    except ValueError:
        return path


def _caller_in_tests(skip: int = 2):
    """(file, line) of the nearest caller frame in tests/, or (None, None)."""
    f = sys._getframe(skip)
    tests = common.TESTS + os.sep
    while f is not None:
        name = f.f_code.co_filename
        if name.startswith(tests) and not name.endswith("_stubs.py"):
            return name, f.f_lineno
        f = f.f_back
    return None, None


_assert_lines_cache = {}


def assert_lines(path: str) -> frozenset:
    """Lines of ``path`` where a bare ``assert`` statement starts (read once
    per process: this runs for every line of a test module)."""
    hit = _assert_lines_cache.get(path)
    if hit is not None:
        return hit
    try:
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        lines = frozenset(n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert))
    except (OSError, SyntaxError, ValueError):
        lines = frozenset()
    _assert_lines_cache[path] = lines
    return lines


def _thread_tag() -> str:
    diag = sys.modules.get("diag")
    try:
        return diag.thread_tag() if diag else threading.current_thread().name
    except Exception:
        return threading.current_thread().name


# ---------------------------------------------------------------- records

class Screen:
    __slots__ = ("key", "sid", "tag", "title", "kind", "obj", "last", "last_t", "saved", "grab", "render_fn",
                 "bound", "marks", "said")
    _serial = 0

    def __init__(self, key, tag, title, kind, obj=None, render_fn=None, bound=False):
        Screen._serial += 1
        self.sid = Screen._serial       # stays when the tag changes (S1 -> W1 once a bot claims it)
        self.key, self.tag, self.title, self.kind = key, tag, title, kind
        self.obj = obj                  # keeps id(obj) unique while the test runs
        self.last = None                # last picture (BGR / BGRA / gray ndarray)
        self.last_t = 0.0
        self.saved = None               # identity of the last picture queued
        self.grab = None                # last rectangle the bot grabbed (x, y, w, h)
        self.render_fn = render_fn      # real clients: called by the sampler
        self.bound = bound              # the tag is the bot's own (W1...)
        self.marks = collections.deque(maxlen=10)   # (monotonic, win xy or None, action, outside) for the live picture
        self.said = ""                  # last input, for the live picture's title bar


class TestRec:
    def __init__(self, nodeid, folder, t0, main_thread, test_code, file, line):
        self.nodeid, self.dir, self.t0 = nodeid, folder, t0
        self.main_thread, self.test_code = main_thread, test_code
        self.file, self.line = file, line
        self.n = 0
        self.dropped = 0
        self.counts = collections.Counter()
        self.asserts = collections.Counter()      # pass / fail / ctx / ran
        self.frames_n = 0
        self.line_events = 0
        self.screens = {}
        self.lines = {}                           # file -> set of lines run
        self.cur = None                           # (file, line) the test's thread is on
        self.last_line = None
        self.last = None
        self.phase = "setup"
        self.outcome = None
        self.longrepr = None
        self.session = None                       # real-client run folder of this test's session
        self.shared_session = None
        self.fh = open(os.path.join(folder, "events.jsonl"), "a", encoding="utf-8")


# ---------------------------------------------------------------- step gate

class Stepper:
    """Holds bot inputs and test lines until the dashboard says go.

    control.json: {"seq": n, "cmd": "next" | "continue" | "pause" |
    "to_assert" | "stop", "breaks": {"lines", "moves", "clicks", "keys"},
    "windows": ["W1", ...] or null}. ``next`` lets the oldest held thread
    go on; the clock runs until something is held again."""

    def __init__(self, rec: "Recorder"):
        self.rec = rec
        self.cond = threading.Condition()
        self.held = []                      # [{ticket, kind, tag, text, i, thread}]
        self.released = set()
        self.ticket = 0
        self.free = False
        self.until = None                   # "assert": run until the next assertion
        self.breaks = {"lines": True, "moves": False, "clicks": True, "keys": True}
        self.windows = None
        self.seq = -1
        self.path = os.path.join(rec.run_dir, "control.json")
        threading.Thread(target=self._poll, name="testviewer-control", daemon=True).start()

    def wants(self, kind: str, tag, action) -> bool:
        if self.free or self.until:
            return False
        if kind == "line":
            return bool(self.breaks.get("lines"))
        if self.windows and tag not in self.windows:
            return False
        if action == "move_to":
            return bool(self.breaks.get("moves"))
        if action in ("key_press", "key_release", "tap_key"):
            return bool(self.breaks.get("keys"))
        if action == "mouse_up":
            return False                    # a pressed button is always released
        return bool(self.breaks.get("clicks"))

    def gate(self, kind: str, tag, action, ev) -> None:
        if not self.wants(kind, tag, action):
            return
        with self.cond:
            self.ticket += 1
            ticket = self.ticket
            self.held.append(dict(ticket=ticket, kind=kind, tag=tag, text=(ev or {}).get("x"),
                                  i=(ev or {}).get("i"), thread=threading.current_thread().name))
            self.rec.clock.pause()
            self.rec.write_live()
            while ticket not in self.released and not self.free:
                self.cond.wait(0.2)
            self.released.discard(ticket)
            self.held = [h for h in self.held if h["ticket"] != ticket]
        self.rec.write_live()

    def on_assert(self) -> None:
        if self.until == "assert":
            self.until = None

    def state(self) -> dict:
        return dict(held=list(self.held), free=self.free, until=self.until, breaks=self.breaks,
                    windows=self.windows, paused=self.rec.clock.paused)

    def command(self, c: dict) -> None:
        cmd = c.get("cmd")
        with self.cond:
            if isinstance(c.get("breaks"), dict):
                self.breaks.update({k: bool(v) for k, v in c["breaks"].items()})
            if "windows" in c:
                self.windows = c["windows"] or None
            if cmd == "next":
                self.free = False
                if self.held:
                    self.released.add(self.held[0]["ticket"])
            elif cmd in ("continue", "stop"):
                self.free = True
            elif cmd == "pause":
                self.free, self.until = False, None
            elif cmd == "to_assert":
                self.free, self.until = False, "assert"
                self.released.update(h["ticket"] for h in self.held)
            if cmd in ("next", "continue", "stop", "to_assert"):
                self.rec.clock.resume()
            self.cond.notify_all()
        self.rec.write_live()

    def _poll(self) -> None:
        while True:
            c = common.read_json(self.path)
            if isinstance(c, dict) and int(c.get("seq", -1)) > self.seq:
                self.seq = int(c["seq"])
                try:
                    self.command(c)
                except Exception:
                    pass
            _real_sleep(0.1)


# ---------------------------------------------------------------- recorder

class Recorder:
    def __init__(self, run_dir: str, step: bool = False, detail: bool = False):
        self.run_dir = run_dir
        self.worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        self.phase = os.environ.get(common.ENV_PHASE, "")
        name = "-".join(p for p in (self.phase, self.worker, str(os.getpid())) if p)
        os.makedirs(os.path.join(run_dir, "live"), exist_ok=True)
        self.live_path = os.path.join(run_dir, "live", f"{name}.json")
        self.step = step
        self.detail = detail
        self.clock = FrozenClock() if step else None
        self.test: Optional[TestRec] = None
        self.lock = threading.RLock()
        self._live_lock = threading.Lock()
        self.frames = queue.Queue(maxsize=48)
        self.wake = threading.Event()
        self.module_sessions = {}           # module file -> (test dir, run folder)
        self._codes = set()
        self._monitoring = False
        self._diag_was = None
        self._dirty = False
        self.stepper = Stepper(self) if step else None
        threading.Thread(target=self._writer, name="testviewer-writer", daemon=True).start()

    # ------------------------------------------------------------ time
    def now(self) -> float:
        return self.clock.perf_counter() if self.clock else _real_perf()

    # ------------------------------------------------------------ test lifecycle
    def begin(self, item) -> None:
        ensure_patched()
        nodeid = item.nodeid
        folder = os.path.join(self.run_dir, "t", common.test_dir_name(nodeid))
        os.makedirs(os.path.join(folder, "frames"), exist_ok=True)
        func = getattr(item, "function", None) or getattr(item, "obj", None)
        func = getattr(func, "__func__", func)
        code = getattr(func, "__code__", None)
        path = str(getattr(item, "path", "") or getattr(item, "fspath", ""))
        line = (item.location[1] + 1) if getattr(item, "location", None) else None
        with self.lock:
            self.test = TestRec(nodeid, folder, self.now(), threading.get_ident(), code, path, line)
            shared = self.module_sessions.get(path)
            if shared:
                self.test.shared_session = {"dir": shared[0], "folder": shared[1]}
        self._write_meta()
        module = getattr(item, "module", None)
        if module is not None:
            self._watch_module(module)
        if self.detail:
            diag = sys.modules.get("diag")
            if diag is not None:
                self._diag_was = diag.ENABLED
                diag.ENABLED = True
        self.emit("phase", "setup")
        self.write_live()

    def set_phase(self, phase: str) -> None:
        t = self.test
        if t is not None:
            t.phase = phase
            self.emit("phase", phase)

    def on_report(self, report) -> None:
        t = self.test
        if t is None:
            return
        if report.failed:
            t.outcome = "failed" if report.when == "call" else f"error in {report.when}"
        elif report.skipped and t.outcome is None:
            t.outcome = "skipped"
        elif report.when == "call" and t.outcome is None:
            t.outcome = "passed"
        fields = {"when": report.when, "outcome": report.outcome, "dur": round(report.duration, 3)}
        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        if crash is not None:
            fields["src"] = f"{_rel(crash.path)}:{crash.lineno}"
            fields["msg"] = str(crash.message)[:2000]
        if report.failed:
            t.longrepr = (getattr(report, "longreprtext", "") or str(report.longrepr))[:20000]
            fields["err"] = t.longrepr[-6000:]
        elif report.skipped:
            lr = report.longrepr
            fields["msg"] = str(lr[2] if isinstance(lr, tuple) and len(lr) == 3 else lr)[:500]
        if getattr(report, "context", None) is not None and report.passed:
            t.counts["subtest passed"] += 1    # a passed subtest: counted, not listed
            return
        if report.when == "call" or report.failed or report.skipped:
            self.emit("result", f"{report.when}: {report.outcome}", **fields)

    def end(self) -> None:
        t = self.test
        if t is None:
            return
        if self.detail and self._diag_was is not None:
            diag = sys.modules.get("diag")
            if diag is not None:
                diag.ENABLED = self._diag_was
        for s in list(t.screens.values()):
            if s.render_fn is None:
                self._queue(s, force=True)       # how the screen looked at the end
        with self.lock:
            self.test = None
            t.fh.close()
        summary = dict(
            nodeid=t.nodeid, outcome=t.outcome or "passed", duration=round(self.now() - t.t0, 3),
            counts=dict(t.counts), asserts=dict(t.asserts), frames=t.frames_n, dropped=t.dropped,
            screens=[dict(tag=s.tag, sid=s.sid, title=s.title, kind=s.kind) for s in t.screens.values()],
            lines={_rel(f): sorted(v) for f, v in t.lines.items()},
            session=t.session, shared_session=t.shared_session, stepped=self.step, detail=self.detail,
            file=_rel(t.file) if t.file else None, line=t.line, worker=self.worker, phase=self.phase,
            error=t.longrepr)
        common.write_json(os.path.join(t.dir, "summary.json"), summary)
        self._write_meta(t)
        self.write_live()

    def close(self) -> None:
        self.end()
        try:
            os.remove(self.live_path)
        except OSError:
            pass

    def _write_meta(self, t: Optional[TestRec] = None) -> None:
        t = t or self.test
        if t is None:
            return
        common.write_json(os.path.join(t.dir, "meta.json"), dict(
            nodeid=t.nodeid, file=_rel(t.file) if t.file else None, line=t.line, worker=self.worker,
            phase=self.phase, pid=os.getpid(), step=self.step, detail=self.detail, started=time.time(),
            session=t.session, shared_session=t.shared_session))

    # ------------------------------------------------------------ events
    def emit(self, kind: str, text: str = "", tag=None, **fields):
        t = self.test
        if t is None:
            return None
        with self.lock:
            if self.test is not t:
                return None
            t.counts[kind] += 1
            if t.n >= MAX_EVENTS and kind not in ("result", "phase"):
                t.dropped += 1
                return None
            ev = {"i": t.n, "t": round(self.now() - t.t0, 4), "k": kind, "x": text}
            if tag:
                ev["tag"] = tag
            if t.phase != "call":
                ev["ph"] = t.phase
            ev.update(fields)
            try:
                t.fh.write(json.dumps(ev, separators=(",", ":"), default=str) + "\n")
                t.fh.flush()
            except (OSError, ValueError):
                return None
            t.n += 1
            t.last = ev
            self._dirty = True
        return ev

    # ------------------------------------------------------------ screens
    def _screen(self, obj, title: str, kind: str = "sim", key=None) -> Optional[Screen]:
        t = self.test
        if t is None:
            return None
        key = id(obj) if key is None else key
        s = t.screens.get(key)
        tag = _thread_tag()
        own = bool(_WTAG.match(tag or "")) and not any(x.tag == tag and x.key != key for x in t.screens.values())
        if s is None:
            with self.lock:
                if own:
                    s = Screen(key, tag, title, kind, obj=obj, bound=True)
                else:
                    n = 1 + sum(1 for x in t.screens.values() if not x.bound)
                    s = Screen(key, f"S{n}", title, kind, obj=obj)
                t.screens[key] = s
        elif own and not s.bound:
            s.tag, s.bound = tag, True
        return s

    def by_tag(self, tag) -> Optional[Screen]:
        t = self.test
        if t is None:
            return None
        for s in list(t.screens.values()):
            if s.tag == tag:
                return s
        return None

    def screen_of_bot(self, tag) -> Optional[Screen]:
        """The screen a bot with this tag looks at: its own, else the screen
        last drawn by a thread without a bot tag (a unit test calling the
        bot's methods itself), which then takes the bot's tag."""
        s = self.by_tag(tag)
        if s is not None or self.test is None or not _WTAG.match(tag or ""):
            return s
        free = [x for x in list(self.test.screens.values()) if not x.bound and x.kind == "sim"]
        if not free:
            return None
        s = max(free, key=lambda x: x.last_t)
        s.tag, s.bound = tag, True
        return s

    def on_render(self, obj, frame) -> None:
        s = self._screen(obj, type(obj).__name__)
        if s is not None and frame is not None:
            first = s.last is None
            s.last, s.last_t = frame, self.now()
            if first:
                self._queue(s)

    def on_grab(self, obj, rect) -> None:
        s = self._screen(obj, type(obj).__name__)
        if s is not None:
            try:
                s.grab = [int(v) for v in rect[:4]]
            except (TypeError, ValueError):
                pass

    def add_window(self, tag: str, title: str, render_fn) -> None:
        """A real client's window: the sampler calls ``render_fn`` for it."""
        t = self.test
        if t is None:
            return
        with self.lock:
            t.screens[("window", tag)] = Screen(("window", tag), tag, title, "window", render_fn=render_fn,
                                                bound=True)
        self.wake.set()

    def note_session(self, folder: str) -> None:
        t = self.test
        if t is None:
            return
        t.session = folder
        if t.file:
            self.module_sessions[t.file] = (os.path.basename(t.dir), folder)
        self.emit("session", folder)
        self._write_meta()

    def on_fixture(self, path: str, img) -> None:
        t = self.test
        if t is None:
            return
        rel = _rel(path)
        s = t.screens.get("fixture")
        if s is None:
            with self.lock:
                s = t.screens["fixture"] = Screen("fixture", "fixture", rel, "fixture")
        elif s.title == rel and s.last is not None:
            t.counts["fixture"] += 1          # the same picture again (subtests): counted, not stored
            return
        s.title, s.last, s.last_t = rel, img, self.now()
        self._queue(s, force=True)
        h, w = img.shape[:2]
        self.emit("fixture", rel, size=[w, h])

    def _queue(self, s: Screen, force: bool = False) -> None:
        t = self.test
        f = s.last
        if t is None or f is None:
            return
        ident = (id(f), s.last_t)
        if ident == s.saved or t.frames_n >= MAX_FRAMES:
            return
        s.saved = ident
        t.frames_n += 1
        item = (t, s, s.title, f, round(s.last_t - t.t0, 4), t.frames_n, s.grab)
        try:
            if force:
                self.frames.put(item, timeout=0.3)
            else:
                self.frames.put_nowait(item)
        except queue.Full:
            t.frames_n -= 1
            s.saved = None

    # ------------------------------------------------------------ actions
    def on_action(self, human, name: str, args, kwargs) -> None:
        t = self.test
        if t is None:
            return
        tag = getattr(human, "diag_tag", None) or _thread_tag()
        pos = None
        if name == "move_to":
            x = args[0] if args else kwargs.get("x")
            y = args[1] if len(args) > 1 else kwargs.get("y")
            pos = (float(x), float(y))
            human._tv_pos = pos
            text = f"move to ({int(x)}, {int(y)})"
        elif name in ("click", "mouse_down", "mouse_up"):
            button = args[0] if args else kwargs.get("button", "left")
            pos = getattr(human, "_tv_pos", None)
            text = f"{name.replace('_', ' ')} {button}"
            hold = args[1] if len(args) > 1 else kwargs.get("hold")
            if name == "click" and hold:
                text += f" (hold {hold * 1000:.0f} ms)"
        else:
            key = args[0] if args else kwargs.get("key")
            label = getattr(key, "name", None) or getattr(key, "char", None) or str(key)
            text = f"{name.replace('_', ' ')} {label}"
        fields = {"a": name}
        if pos is not None:
            fields["pos"] = [int(pos[0]), int(pos[1])]
            try:
                if human.window_rect is not None:
                    left, top, w, h = human.window_rect()
                    fields["win"] = [int(pos[0] - left), int(pos[1] - top)]
                    if not (0 <= pos[0] - left < w and 0 <= pos[1] - top < h):
                        fields["outside"] = True
            except Exception:
                pass
            if name == "move_to" and "win" in fields:
                # window coordinates read better (the desktop ones stay in "pos")
                text = "move to ({}, {})".format(*fields["win"])
            if fields.get("outside"):
                text += "  OUTSIDE the window"
        s = self.screen_of_bot(tag)
        if s is not None:
            s.marks.append((_real_mono(), fields.get("win"), name, bool(fields.get("outside"))))
            s.said = text
            if s.render_fn is not None:
                self.wake.set()
            else:
                self._queue(s, force=True)
            if s.grab:
                fields["grab"] = s.grab
        ev = self.emit("action", text, tag=tag, **fields)
        if self.stepper is not None and ev is not None:
            self.stepper.gate("action", tag, name, ev)

    def on_status(self, bot, msg) -> None:
        self.emit("status", str(msg), tag=getattr(bot, "diag_tag", None))

    def on_game_event(self, game, kind, detail) -> None:
        s = self._screen(game, type(game).__name__)
        self.emit("game", f"{kind} {detail}".strip(), tag=s.tag if s else None, ev=kind)

    def on_assert(self, name, args, kwargs, ok, err=None) -> None:
        t = self.test
        if t is None:
            return
        t.asserts["pass" if ok is True else "fail" if ok is False else str(ok)] += 1
        if ok is not False and t.counts["assert"] >= MAX_ASSERT_EVENTS:
            t.counts["assert"] += 1
            t.dropped += 1
            return
        file, line = _caller_in_tests(3)
        parts = [_short(a) for a in args] + [f"{k}={_short(v)}" for k, v in kwargs.items()]
        fields = {"ok": ok, "fn": name}
        if file:
            fields["src"] = f"{_rel(file)}:{line}"
            fields["code"] = linecache.getline(file, line).strip()[:300]
        if err:
            fields["err"] = str(err)[:1500]
        self.emit("assert", f"{name}({', '.join(parts)})"[:240], **fields)
        if self.stepper is not None:
            self.stepper.on_assert()

    # ------------------------------------------------------------ lines
    def _watch_module(self, module) -> None:
        mon = getattr(sys, "monitoring", None)
        if mon is None:
            return
        if not self._monitoring:
            try:
                mon.use_tool_id(MONITOR_TOOL, "fishbot-testviewer")
            except ValueError:
                return
            mon.register_callback(MONITOR_TOOL, mon.events.LINE, self._on_line)
            self._monitoring = True
        file = getattr(module, "__file__", None)
        if not file:
            return
        for code in _codes_of(module, file):
            if code not in self._codes:
                try:
                    mon.set_local_events(MONITOR_TOOL, code, mon.events.LINE)
                    self._codes.add(code)
                except (ValueError, TypeError):
                    pass

    def _on_line(self, code, line):
        t = self.test
        if t is None:
            return None
        file = code.co_filename
        hits = t.lines.get(file)
        if hits is None:
            hits = t.lines[file] = set()
        hits.add(line)
        main = threading.get_ident() == t.main_thread
        if main:
            t.cur = (_rel(file), line)
        if line in assert_lines(file):
            t.asserts["ran"] += 1
            if t.counts["assert"] >= MAX_ASSERT_EVENTS:
                t.counts["assert"] += 1
                t.dropped += 1
            else:
                self.emit("assert", linecache.getline(file, line).strip()[:300], ok="ran",
                          src=f"{_rel(file)}:{line}", fn="assert")
            if self.stepper is not None:
                self.stepper.on_assert()
        if main and code is t.test_code and (file, line) != t.last_line:
            t.last_line = (file, line)
            ev = None
            if t.line_events < MAX_LINE_EVENTS or self.stepper is not None:
                t.line_events += 1
                ev = self.emit("line", linecache.getline(file, line).strip()[:300], src=f"{_rel(file)}:{line}")
            if self.stepper is not None and ev is not None:
                self.stepper.gate("line", None, None, ev)
        return None

    # ------------------------------------------------------------ live state / writer
    def write_live(self) -> None:
        t = self.test
        state = dict(worker=self.worker, phase=self.phase, pid=os.getpid(), t=time.time(),
                     test=t.nodeid if t else None, dir=os.path.basename(t.dir) if t else None,
                     n=t.n if t else 0, last=t.last if t else None,
                     line=list(t.cur) if t and t.cur else None,
                     screens=[dict(tag=s.tag, sid=s.sid, title=s.title, kind=s.kind) for s in t.screens.values()]
                     if t else [],
                     step=self.stepper.state() if self.stepper else None)
        with self._live_lock:
            try:
                common.write_json(self.live_path, state)
            except OSError:
                pass
        self._dirty = False

    def _watched(self, t, now) -> bool:
        """True while the dashboard shows this test's live picture (it
        touches t/<test>/watch while its stream is open)."""
        if now - self._watch_checked >= 0.25:
            self._watch_checked = now
            try:
                self._watch_on = time.time() - os.path.getmtime(os.path.join(t.dir, "watch")) < 2.0
            except OSError:
                self._watch_on = False
        return self._watch_on

    def _writer(self) -> None:
        last_sample = last_live = last_frame = last_windows = 0.0
        self._watch_checked, self._watch_on, self._live_sig = 0.0, False, None
        while True:
            t = self.test
            watched = t is not None and self._watched(t, _real_mono())
            try:
                item = self.frames.get(timeout=0.01 if watched else 0.2)
            except queue.Empty:
                item = None
            if item is not None:
                try:
                    self._write_frame(item)
                except Exception:
                    pass
            now = _real_mono()
            if watched and now - last_windows >= 1.0 / LIVE_WINDOW_FPS:
                last_windows = now
                self._read_windows(t)
            if now - last_sample >= SAMPLE_EVERY or self.wake.is_set():
                self.wake.clear()
                last_sample = now
                self._sample()
            if watched and now - last_frame >= 1.0 / LIVE_FPS:
                last_frame = now
                try:
                    self._write_live_picture(t, now)
                except Exception:
                    pass
            if self._dirty and now - last_live >= LIVE_EVERY:
                last_live = now
                self.write_live()

    def _read_windows(self, t) -> None:
        for s in list(t.screens.values()):
            if s.render_fn is not None:
                try:
                    frame = s.render_fn()
                except Exception:
                    frame = None
                if frame is not None:
                    s.last, s.last_t = frame, self.now()

    def _write_live_picture(self, t, now) -> None:
        """All screens of the test in one picture, with the bots' last
        inputs drawn on them: t/<test>/live.jpg (the dashboard streams it)."""
        import cv2
        import numpy as np
        screens = [s for s in list(t.screens.values()) if s.last is not None]
        if not screens:
            return
        recent = any(s.marks and now - s.marks[-1][0] < 1.0 for s in screens)
        sig = tuple((s.sid, id(s.last), s.last_t, s.tag) for s in screens)
        if sig == self._live_sig and not recent:
            return
        self._live_sig = sig
        order = lambda s: (0 if s.kind == "fixture" else 1 if _WTAG.match(s.tag) else 2,
                           int(s.tag[1:]) if _WTAG.match(s.tag) else 0, s.sid)
        screens.sort(key=order)
        cols = 1 if len(screens) == 1 else 2 if len(screens) <= 4 else 3
        width = LIVE_TILE[cols]
        tiles = []
        for s in screens:
            f = s.last
            if f.ndim == 2:
                f = cv2.cvtColor(f, cv2.COLOR_GRAY2BGR)
            elif f.shape[2] == 4:
                f = f[:, :, :3]
            h, w = f.shape[:2]
            sc = min(width / max(1, w), 3.0)
            tile = cv2.resize(f, (max(1, int(w * sc)), max(1, int(h * sc))),
                              interpolation=cv2.INTER_AREA if sc < 1 else cv2.INTER_NEAREST)
            if not tile.flags.writeable or tile is f:
                tile = tile.copy()
            if s.grab:
                x, y, gw, gh = s.grab
                cv2.rectangle(tile, (int(x * sc), int(y * sc)), (int((x + gw) * sc), int((y + gh) * sc)),
                              (90, 180, 240), 1)
            for when, win, action, outside in list(s.marks):
                age = now - when
                if age > 1.2 or not win:
                    continue
                k = 1.0 - age / 1.2
                color = (int(107 * k), int(107 * k), int(255 * k)) if outside else \
                    (int(255 * k), int(167 * k), int(106 * k))
                px, py = int(win[0] * sc), int(win[1] * sc)
                if action == "move_to":
                    cv2.drawMarker(tile, (px, py), color, cv2.MARKER_CROSS, 14, 1)
                else:
                    cv2.circle(tile, (px, py), int(8 + 10 * (1 - k)), color, 2, cv2.LINE_AA)
                    cv2.circle(tile, (px, py), 3, color, -1)
            bar = np.full((22, tile.shape[1], 3), (36, 31, 27), np.uint8)
            label = f"{s.tag}  {s.title}" + (f"   {s.said}" if s.said else "")
            cv2.putText(bar, label[:90], (6, 16), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (233, 222, 216), 1, cv2.LINE_AA)
            tiles.append(np.vstack([bar, tile]))
        rows = [tiles[i:i + cols] for i in range(0, len(tiles), cols)]
        full_w = max(sum(x.shape[1] for x in r) + 4 * (len(r) - 1) for r in rows)
        heights = [max(x.shape[0] for x in r) for r in rows]
        canvas = np.full((sum(heights) + 4 * (len(rows) - 1), full_w, 3), (20, 17, 14), np.uint8)
        y = 0
        for r, rh in zip(rows, heights):
            x = 0
            for tile in r:
                canvas[y:y + tile.shape[0], x:x + tile.shape[1]] = tile
                x += tile.shape[1] + 4
            y += rh + 4
        ok, buf = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 78])
        if ok:
            path = os.path.join(t.dir, "live.jpg")
            with open(path + ".tmp", "wb") as fh:
                fh.write(buf.tobytes())
            os.replace(path + ".tmp", path)

    def _sample(self) -> None:
        t = self.test
        if t is None:
            return
        for s in list(t.screens.values()):
            if s.render_fn is not None:
                try:
                    frame = s.render_fn()
                except Exception:
                    frame = None
                if frame is not None:
                    s.last, s.last_t = frame, self.now()
            self._queue(s)

    def _write_frame(self, item) -> None:
        import cv2
        t, screen, title, frame, rel_t, n, grab = item
        tag = screen.tag
        h, w = frame.shape[:2]
        if frame.ndim == 3 and frame.shape[2] == 4:
            frame = frame[:, :, :3]
        scale = min(1.0, FRAME_WIDTH / max(1, w))
        small = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA) if scale < 1.0 else frame
        ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        if not ok:
            return
        name = f"frames/{n:06d}_{re.sub(r'[^A-Za-z0-9]', '', tag)}.jpg"
        with open(os.path.join(t.dir, name), "wb") as f:
            f.write(buf.tobytes())
        rec = {"t": rel_t, "s": tag, "sid": screen.sid, "f": name, "w": w, "h": h, "ti": title}
        if grab:
            rec["g"] = grab
        common.append_jsonl(os.path.join(t.dir, "frames.jsonl"), rec)


def _codes_of(module, file):
    """Code objects of the functions and methods defined in ``module``
    (nested functions included)."""
    seen = set()
    out = []

    def add(code):
        if code in seen or getattr(code, "co_filename", None) != file:
            return
        seen.add(code)
        out.append(code)
        for c in code.co_consts:
            if hasattr(c, "co_code"):
                add(c)

    def visit(obj, depth=0):
        if isinstance(obj, (staticmethod, classmethod)):
            obj = obj.__func__
        if isinstance(obj, property):
            for f in (obj.fget, obj.fset, obj.fdel):
                if f is not None:
                    visit(f, depth)
            return
        code = getattr(obj, "__code__", None)
        if code is not None:
            add(code)
        elif isinstance(obj, type) and depth < 3 and getattr(obj, "__module__", None) == module.__name__:
            for v in list(vars(obj).values()):
                visit(v, depth + 1)

    for v in list(vars(module).values()):
        visit(v)
    return out


# ---------------------------------------------------------------- patches

def _rec_live():
    r = RECORDER
    return r if r is not None and r.test is not None else None


def _wrap_action(name, orig):
    @functools.wraps(orig)
    def action(self, *args, **kwargs):
        r = _rec_live()
        if r is not None:
            try:
                r.on_action(self, name, args, kwargs)
            except Exception:
                pass
        return orig(self, *args, **kwargs)
    return action


def _patch_humanizer(mod) -> None:
    cls = getattr(mod, "Humanizer", None)
    if cls is None or cls.__dict__.get("_tv_patched"):
        return
    for name in ("move_to", "click", "mouse_down", "mouse_up", "key_press", "key_release", "tap_key"):
        if name in cls.__dict__:
            setattr(cls, name, _wrap_action(name, cls.__dict__[name]))
    cls._tv_patched = True


def _wrap_status(bot, cb):
    if cb is None or getattr(cb, "_tv", False):
        return cb

    def status(msg, *a, **k):
        r = _rec_live()
        if r is not None:
            try:
                r.on_status(bot, msg)
            except Exception:
                pass
        return cb(msg, *a, **k)
    status._tv = True
    status.__wrapped__ = cb
    return status


def _patch_fishing_bot(mod) -> None:
    cls = getattr(mod, "FishingBot", None)
    if cls is None or cls.__dict__.get("_tv_patched"):
        return
    prop = cls.__dict__.get("on_status_update")
    if isinstance(prop, property) and prop.fset is not None:
        cls.on_status_update = property(prop.fget, lambda self, v, _set=prop.fset: _set(self, _wrap_status(self, v)))
    cls._tv_patched = True


def _patch_jigsaw_bot(mod) -> None:
    cls = getattr(mod, "JigsawBot", None)
    if cls is None or cls.__dict__.get("_tv_patched"):
        return

    def get(self):
        d = self.__dict__
        return d["_tv_on_status_update"] if "_tv_on_status_update" in d else d.get("on_status_update")

    def set_(self, v):
        self.__dict__["_tv_on_status_update"] = _wrap_status(self, v)
    cls.on_status_update = property(get, set_)
    cls._tv_patched = True


def _patch_screen_class(cls, events: bool = False) -> None:
    if cls is None or cls.__dict__.get("_tv_patched"):
        return
    render, grab = cls.__dict__.get("render"), cls.__dict__.get("grab")
    if render is not None:
        @functools.wraps(render)
        def r(self, *a, **k):
            frame = render(self, *a, **k)
            rec = _rec_live()
            if rec is not None:
                rec.on_render(self, frame)
            return frame
        cls.render = r
    if grab is not None:
        @functools.wraps(grab)
        def g(self, *a, **k):
            rec = _rec_live()
            if rec is not None and len(a) >= 4:
                rec.on_grab(self, a)
            return grab(self, *a, **k)
        cls.grab = g
    emit = cls.__dict__.get("_emit")
    if events and emit is not None:
        @functools.wraps(emit)
        def e(self, kind, detail=""):
            rec = _rec_live()
            if rec is not None:
                rec.on_game_event(self, kind, detail)
            return emit(self, kind, detail)
        cls._emit = e
    cls._tv_patched = True


def _patch_cv2(mod) -> None:
    orig = getattr(mod, "imread", None)
    if orig is None or getattr(orig, "_tv", False):
        return
    fixtures = os.path.join(common.TESTS, "fixtures") + os.sep

    def imread(path, *a, **k):
        img = orig(path, *a, **k)
        rec = _rec_live()
        if rec is not None and img is not None and isinstance(path, (str, os.PathLike)):
            full = os.path.abspath(os.fspath(path))
            if full.startswith(fixtures):
                try:
                    rec.on_fixture(full, img)
                except Exception:
                    pass
        return img
    imread._tv = True
    mod.imread = imread


def _patch_diag(mod) -> None:
    orig = getattr(mod, "_write", None)
    if orig is None or getattr(orig, "_tv", False):
        return

    def _write(cat, msg, tag, src, frame_level=False, event=None, t=None, indent=None):
        rec = _rec_live()
        if rec is not None and rec.detail:
            try:
                rec.emit("detail", str(msg)[:600], tag=tag or mod.thread_tag(), cat=cat, src=src)
            except Exception:
                pass
            if mod._session is None:
                return 0        # no session folder: don't pile lines up in the pre-session buffer
        return orig(cat, msg, tag, src, frame_level, event, t, indent)
    _write._tv = True
    mod._write = _write


def _patch_unittest() -> None:
    tc = unittest.TestCase
    if tc.__dict__.get("_tv_patched"):
        return
    for name in list(vars(tc)):
        if not (name.startswith("assert") or name == "fail") or name.startswith("assert_"):
            continue
        orig = vars(tc)[name]
        if not callable(orig):
            continue
        tc_name = name

        def make(orig=orig, tc_name=tc_name):
            @functools.wraps(orig)
            def check(self, *a, **k):
                rec = _rec_live()
                if rec is None or getattr(_tls, "in_assert", False):
                    return orig(self, *a, **k)
                _tls.in_assert = True
                try:
                    try:
                        res = orig(self, *a, **k)
                    except AssertionError as e:
                        rec.on_assert(tc_name, a, k, False, e)
                        raise
                    rec.on_assert(tc_name, a, k, "ctx" if hasattr(res, "__exit__") else True)
                    return res
                finally:
                    _tls.in_assert = False
            return check
        setattr(tc, name, make())
    tc._tv_patched = True


def _wrap_check(name, orig):
    """A check outside unittest.TestCase (mock.assert_*, pytest.raises)."""
    @functools.wraps(orig)
    def check(*a, **k):
        rec = _rec_live()
        if rec is None or getattr(_tls, "in_assert", False):
            return orig(*a, **k)
        _tls.in_assert = True
        try:
            try:
                res = orig(*a, **k)
            except AssertionError as e:
                rec.on_assert(name, a[1:] if name.startswith("mock.") else a, k, False, e)
                raise
            rec.on_assert(name, a[1:] if name.startswith("mock.") else a, k,
                          "ctx" if hasattr(res, "__exit__") else True)
            return res
        finally:
            _tls.in_assert = False
    check._tv = True
    return check


def _patch_mock() -> None:
    from unittest import mock
    cls = mock.NonCallableMock
    if cls.__dict__.get("_tv_patched"):
        return
    for name in list(vars(cls)):
        if name.startswith("assert_") and callable(vars(cls)[name]):
            setattr(cls, name, _wrap_check(f"mock.{name}", vars(cls)[name]))
    cls._tv_patched = True


def _patch_pytest() -> None:
    import pytest
    if not getattr(pytest.raises, "_tv", False):
        pytest.raises = _wrap_check("pytest.raises", pytest.raises)


_PATCHERS = {
    "humanize": _patch_humanizer,
    "fishing_bot": _patch_fishing_bot,
    "jigsaw_bot": _patch_jigsaw_bot,
    "minigame_sim.fishing_game": lambda m: _patch_screen_class(getattr(m, "FishingGame", None), events=True),
    "minigame_sim.jigsaw_game": lambda m: _patch_screen_class(getattr(m, "JigsawGame", None)),
    "_stubs": lambda m: [_patch_screen_class(getattr(m, n, None)) for n in ("SimScreen", "InventoryScreen")],
    "cv2": _patch_cv2,
}


def ensure_patched() -> None:
    """Patches whatever of the watched modules is imported by now (cheap:
    each class is patched once)."""
    if RECORDER is None:
        return
    for name, patch in _PATCHERS.items():
        mod = sys.modules.get(name)
        if mod is not None:
            try:
                patch(mod)
            except Exception:
                pass
    if RECORDER.detail and "diag" in sys.modules:
        _patch_diag(sys.modules["diag"])


class _AfterImport:
    """Meta path finder: patches a watched module right after it is
    imported (bots and sims imported in the middle of a test)."""

    def find_spec(self, name, path=None, target=None):
        if name not in _PATCHERS and name != "diag":
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                break
        else:
            return None
        loader = spec.loader
        run = getattr(loader, "exec_module", None)
        if run is None:
            return spec

        def exec_module(module, _run=run):
            _run(module)
            ensure_patched()
        try:
            loader.exec_module = exec_module
        except (AttributeError, TypeError):
            pass
        return spec


def install(run_dir: str, step: bool = False, detail: bool = False) -> Recorder:
    """Turns the recorder on in this process (once)."""
    global RECORDER
    if RECORDER is not None:
        return RECORDER
    RECORDER = Recorder(run_dir, step=step, detail=detail)
    if RECORDER.clock is not None:
        RECORDER.clock.install()
    _patch_unittest()
    for patch in (_patch_mock, _patch_pytest):
        try:
            patch()
        except Exception:
            pass
    sys.meta_path.insert(0, _AfterImport())
    ensure_patched()
    return RECORDER


def install_from_env() -> Optional[Recorder]:
    run_dir = os.environ.get(common.ENV_RUN)
    if not run_dir:
        return None
    return install(run_dir, step=os.environ.get(common.ENV_STEP) == "1",
                   detail=os.environ.get(common.ENV_DETAIL) == "1")
