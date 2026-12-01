"""The test viewer (tools/testviewer): its recorder in a real pytest run,
step mode, the source catalog and the dashboard's HTTP API.

The recorder patches classes for a whole process, so the runs it records
here are pytest subprocesses with their own run folder in a temporary
directory (never ~/.local/share)."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

from _stubs import ROOT

TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from testviewer import catalog, common, probe, server  # noqa: E402

JIGSAW_TEST = "tests/test_jigsaw_sim.py::JigsawSimTests::test_single_window_plays_cleanly"


def _pytest(run_dir, target, step=False, extra_env=None, timeout=240):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FISHBOT_TESTVIEWER", "PYTEST_XDIST"))}
    env.pop("PYTEST_CURRENT_TEST", None)
    env[common.ENV_RUN] = run_dir
    if step:
        env[common.ENV_STEP] = "1"
    env.update(extra_env or {})
    return subprocess.Popen([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", target],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _summary(run_dir, nodeid):
    return common.read_json(os.path.join(run_dir, "t", common.test_dir_name(nodeid), "summary.json"))


def _events(run_dir, nodeid):
    return common.read_jsonl(os.path.join(run_dir, "t", common.test_dir_name(nodeid), "events.jsonl"))[0]


class RecordingTests(unittest.TestCase):
    """A simulation test recorded the way the dashboard shows it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.run_dir = os.path.join(cls.tmp.name, "run")
        proc = _pytest(cls.run_dir, JIGSAW_TEST)
        cls.output = proc.communicate(timeout=240)[0]
        cls.code = proc.returncode

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_test_passes_while_recorded(self):
        self.assertEqual(self.code, 0, self.output[-3000:])
        self.assertEqual(_summary(self.run_dir, JIGSAW_TEST)["outcome"], "passed")

    def test_bot_inputs_are_recorded_with_window_positions(self):
        actions = [e for e in _events(self.run_dir, JIGSAW_TEST) if e["k"] == "action"]
        self.assertGreater(len(actions), 10)
        clicks = [e for e in actions if e["a"] == "click"]
        self.assertTrue(clicks)
        self.assertTrue(all(e["tag"] == "W1" and len(e["win"]) == 2 for e in clicks), clicks[:3])

    def test_screen_frames_are_stored_for_the_bots_window(self):
        frames, _ = common.read_jsonl(os.path.join(self.run_dir, "t", common.test_dir_name(JIGSAW_TEST),
                                                   "frames.jsonl"))
        self.assertTrue(frames)
        self.assertEqual({f["s"] for f in frames}, {"W1"})
        first = os.path.join(self.run_dir, "t", common.test_dir_name(JIGSAW_TEST), frames[0]["f"])
        with open(first, "rb") as f:
            self.assertEqual(f.read(2), b"\xff\xd8")           # a JPEG
        self.assertEqual((frames[0]["w"], frames[0]["h"]), (800, 600))

    def test_checks_status_lines_and_test_lines_are_in_the_timeline(self):
        ev = _events(self.run_dir, JIGSAW_TEST)
        kinds = {e["k"] for e in ev}
        self.assertTrue({"status", "assert", "line", "result"} <= kinds, kinds)
        checks = [e for e in ev if e["k"] == "assert" and e.get("fn") == "assertGreaterEqual"]
        self.assertTrue(checks and checks[0]["ok"] is True and checks[0]["src"].startswith("tests/test_jigsaw_sim.py:"))
        s = _summary(self.run_dir, JIGSAW_TEST)
        self.assertIn("tests/test_jigsaw_sim.py", s["lines"])

    def test_the_results_file_lists_the_test(self):
        lines, _ = common.read_jsonl(os.path.join(self.run_dir, "tests.jsonl"))
        reports = [x for x in lines if x.get("ev") == "report" and x["when"] == "call"]
        self.assertEqual([(r["id"], r["outcome"]) for r in reports], [(JIGSAW_TEST, "passed")])
        self.assertFalse(os.listdir(os.path.join(self.run_dir, "live")), "the live file is left behind")


class StepModeTests(unittest.TestCase):
    def test_a_held_test_does_not_see_the_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = os.path.join(tmp, "run")
            os.makedirs(os.path.join(run_dir, "live"))
            ctl = os.path.join(run_dir, "control.json")
            seq = [0]

            def send(cmd):
                seq[0] += 1
                common.write_json(ctl, {"seq": seq[0], "cmd": cmd})

            proc = _pytest(run_dir, JIGSAW_TEST, step=True)
            held, deadline = 0, time.time() + 120
            while proc.poll() is None and time.time() < deadline:
                live = [common.read_json(os.path.join(run_dir, "live", n)) for n in os.listdir(
                    os.path.join(run_dir, "live"))]
                st = next((x["step"] for x in live if x and x.get("step")), None)
                if st and st["held"]:
                    held += 1
                    if held == 4:
                        self.assertTrue(st["paused"])
                        time.sleep(3.0)              # a long look at one step
                    send("continue" if held >= 12 else "next")
                    time.sleep(0.12)
                else:
                    time.sleep(0.05)
            out = proc.communicate(timeout=60)[0]
            self.assertEqual(proc.returncode, 0, out[-3000:])
            self.assertGreaterEqual(held, 12)
            s = _summary(run_dir, JIGSAW_TEST)
            self.assertTrue(s["stepped"])
            # the 3 s spent held is not in the test's own clock
            self.assertLess(s["duration"], 3.0 + 2.5, s)


class RealClientHookTests(unittest.TestCase):
    def test_each_client_window_becomes_a_screen(self):
        sys.path.insert(0, os.path.join(TOOLS, "realclient"))
        try:
            import botrun
        finally:
            sys.path.remove(os.path.join(TOOLS, "realclient"))

        class Client:
            def __init__(self, account):
                self.account, self.window, self.geometry = account, 42, {"width": 800, "height": 600}

        class Rec:
            def __init__(self):
                self.windows, self.sessions = [], []

            def note_session(self, folder):
                self.sessions.append(folder)

            def add_window(self, tag, title, render_fn):
                self.windows.append((tag, title, callable(render_fn)))

        run = object.__new__(botrun.BotRun)          # without the hidden-display check
        run.run_dir = "/runs/x/classic"
        run.specs = [("fishing", Client("admin"), 0, {}, [], None), ("jigsaw", Client("admin2"), 1, {}, None, None)]
        rec = Rec()
        run._show_in_viewer(rec)
        self.assertEqual(rec.sessions, ["/runs/x/classic"])
        self.assertEqual(rec.windows, [("W1", "fishing on admin", True), ("W2", "jigsaw on admin2", True)])


class FrozenClockTests(unittest.TestCase):
    def test_time_stands_still_while_paused(self):
        c = probe.FrozenClock()
        a = c.perf_counter()
        c.pause()
        time.sleep(0.15)
        b = c.perf_counter()
        c.resume()
        self.assertLess(b - a, 0.05)
        self.assertGreater(c.offset(), 0.1)

    def test_sleep_waits_out_a_pause(self):
        c = probe.FrozenClock()
        c.pause()
        threading.Timer(0.2, c.resume).start()
        start = time.perf_counter()
        c.sleep(0.05)
        self.assertGreaterEqual(time.perf_counter() - start, 0.2)


class CatalogTests(unittest.TestCase):
    def test_weak_tests_are_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "test_planted.py")
            with open(path, "w") as f:
                f.write('''
import unittest

class Planted(unittest.TestCase):
    """Planted tests."""
    def test_nothing_checked(self):
        x = 1 + 1

    def test_only_in_a_loop(self):
        for v in []:
            self.assertEqual(v, 1)

    def test_truthy(self):
        """Only truthiness."""
        self.assertTrue([1])

    def test_compares(self):
        self.assertEqual(2, 1 + 1)

    def test_via_helper(self):
        check(3)


def check(v):
    assert v == 3
''')
            info = catalog.scan_file(path)
        codes = {t["name"]: {f["code"] for f in t["findings"]} for t in info["tests"]}
        self.assertIn("no-assert", codes["test_nothing_checked"])
        self.assertIn("asserts-in-loop", codes["test_only_in_a_loop"])
        self.assertIn("truthy-only", codes["test_truthy"])
        self.assertEqual(codes["test_compares"], set())
        self.assertEqual(codes["test_via_helper"], set())

    def test_runtime_findings(self):
        t = dict(nodeid="tests/x.py::T::test_a", file="tests/x.py", kinds=["sim"],
                 asserts=[dict(line=10), dict(line=12)])
        hist = {"tests/x.py::T::test_a": [
            dict(outcome="passed", asserts={}, counts={}, lines={"tests/x.py": [10]}, started=time.time() + 1e6),
            dict(outcome="failed", asserts={"fail": 1}, counts={"action": 3}, lines={}, started=0)]}
        codes = {f["code"] for f in catalog.runtime_findings({t["nodeid"]: t}, hist)[t["nodeid"]]}
        self.assertEqual(codes, {"no-check-ran", "flaky", "sim-no-input", "assert-never-ran"})

    def test_the_whole_suite_parses(self):
        files = catalog.scan()["files"]
        self.assertFalse([f["file"] for f in files if f.get("error")])
        self.assertGreater(sum(len(f["tests"]) for f in files), 500)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._home = os.environ.get("FISHBOT_TESTVIEWER_HOME")
        os.environ["FISHBOT_TESTVIEWER_HOME"] = os.path.join(self.tmp.name, "runs")
        self._reviews, server.REVIEWS = server.REVIEWS, os.path.join(self.tmp.name, "reviews.json")
        self.httpd = server.serve(port=0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.REVIEWS = self._reviews
        if self._home is None:
            os.environ.pop("FISHBOT_TESTVIEWER_HOME", None)
        else:
            os.environ["FISHBOT_TESTVIEWER_HOME"] = self._home
        self.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return r.read()

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_a_recorded_run_is_served(self):
        run = common.new_run("planted")
        stamp = os.path.basename(run)
        nodeid = "tests/test_x.py::T::test_a"
        d = os.path.join(run, "t", common.test_dir_name(nodeid))
        os.makedirs(os.path.join(d, "frames"))
        for ev in ({"ev": "collected", "ids": [nodeid]}, {"ev": "start", "id": nodeid, "dir": os.path.basename(d)},
                   {"ev": "report", "id": nodeid, "when": "call", "outcome": "failed", "dur": 0.5, "err": "boom"},
                   {"ev": "report", "id": nodeid, "when": "teardown", "outcome": "passed", "dur": 0}):
            common.append_jsonl(os.path.join(run, "tests.jsonl"), ev)
        common.append_jsonl(os.path.join(d, "events.jsonl"), {"i": 0, "t": 0.1, "k": "action", "x": "click"})
        with open(os.path.join(d, "frames", "000001_W1.jpg"), "wb") as f:
            f.write(b"\xff\xd8jpeg")
        common.append_jsonl(os.path.join(d, "frames.jsonl"), {"t": 0.0, "s": "W1", "f": "frames/000001_W1.jpg",
                                                             "w": 800, "h": 600})
        runs = json.loads(self.get("/api/runs"))
        self.assertEqual([r["stamp"] for r in runs], [stamp])
        st = json.loads(self.get(f"/api/run?stamp={stamp}"))
        self.assertEqual(st["tests"][nodeid]["outcome"], "failed")
        self.assertEqual(st["tests"][nodeid]["err"], "boom")
        data = json.loads(self.get(f"/api/test?stamp={stamp}&dir={os.path.basename(d)}"))
        self.assertEqual([e["x"] for e in data["events"]], ["click"])
        self.assertEqual(self.get(f"/runs/{stamp}/t/{os.path.basename(d)}/frames/000001_W1.jpg"), b"\xff\xd8jpeg")
        self.assertIn(b"Test viewer", self.get("/"))

    def test_paths_outside_the_runs_are_refused(self):
        for path in ("/api/source?file=../src/diag.py", "/api/source?file=tests/../../etc/passwd",
                     "/api/session?path=/etc&name=passwd", "/static/../server.py"):
            with self.assertRaises(urllib.error.HTTPError, msg=path):
                self.get(path)

    def test_reviews_are_saved(self):
        code, data = self.post("/api/review", {"nodeid": "tests/a.py::t", "flag": "weak", "note": "checks nothing"})
        self.assertEqual(code, 200)
        self.assertEqual(data["tests/a.py::t"]["flag"], "weak")
        self.assertEqual(common.read_json(server.REVIEWS)["tests/a.py::t"]["note"], "checks nothing")
        code, _ = self.post("/api/review", {"nodeid": "tests/a.py::t", "flag": "great"})
        self.assertEqual(code, 400)

    def test_the_live_picture_is_streamed_while_the_test_runs(self):
        run = common.new_run("live")
        stamp, d = os.path.basename(run), os.path.join(run, "t", "x_test")
        os.makedirs(d)
        jpeg = b"\xff\xd8" + b"x" * 100 + b"\xff\xd9"
        with open(os.path.join(d, "live.jpg"), "wb") as f:
            f.write(jpeg)
        threading.Timer(0.3, lambda: common.write_json(os.path.join(d, "summary.json"), {})).start()
        with urllib.request.urlopen(self.base + f"/api/stream?stamp={stamp}&dir=x_test", timeout=10) as r:
            self.assertIn("multipart/x-mixed-replace", r.headers["Content-Type"])
            body = r.read()                     # ends 3 s after the test is over
        self.assertIn(jpeg, body)
        self.assertTrue(os.path.exists(os.path.join(d, "watch")), "the recorder is not told someone watches")

    def test_launch_refuses_what_it_cannot_run(self):
        for body in ({"kind": "step", "targets": ["tests/realclient/test_classic.py::test_paste_as_bait"]},
                     {"kind": "step", "targets": ["tests/test_a.py", "tests/test_b.py"]},
                     {"kind": "tests", "targets": ["tests/realclient/test_nope.py"]},
                     {"kind": "nonsense", "targets": []},
                     {"kind": "tests", "targets": ["; rm -rf /"]},
                     {"kind": "tests", "targets": []}):
            code, _ = self.post("/api/launch", body)
            self.assertEqual(code, 400, body)


if __name__ == "__main__":
    unittest.main()
