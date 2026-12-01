"""
pytest plugin of the test viewer. tests/conftest.py registers it when
FISHBOT_TESTVIEWER_RUN names a run folder (tools/run_tests.py --viewer, or a
run started from the dashboard).

- The process that sees every result (the xdist controller, or the only
  process of a serial run) writes runs/<stamp>/tests.jsonl: what was
  collected, when each test started, each phase's result.
- Each process that runs tests records them with probe.Recorder: one folder
  per test with its events and frames.
"""

from __future__ import annotations

import os
import sys
import time

import pytest

from . import common, probe


def _worker_of(report) -> str:
    node = getattr(report, "node", None)
    gw = getattr(node, "gateway", None)
    if gw is not None:
        return str(getattr(gw, "id", "?"))
    return os.environ.get("PYTEST_XDIST_WORKER", "main")


class ViewerPlugin:
    def __init__(self, config, run_dir: str):
        self.run_dir = run_dir
        self.tests_path = os.path.join(run_dir, "tests.jsonl")
        self.is_worker = hasattr(config, "workerinput")
        numprocesses = getattr(config.option, "numprocesses", None)
        self.is_controller = not self.is_worker and bool(numprocesses) and getattr(config.option, "dist", "no") != "no"
        self.phase = os.environ.get(common.ENV_PHASE, "")
        self.collected = False
        # Tests run here unless this is the xdist controller
        self.rec = None if self.is_controller else probe.install_from_env()

    def _log(self, **obj) -> None:
        if self.is_worker:
            return
        obj.setdefault("phase", self.phase)
        obj.setdefault("t", time.time())
        common.append_jsonl(self.tests_path, obj)

    # ------------------------------------------------------------ run-wide
    def pytest_sessionstart(self, session):
        self._log(ev="session", pid=os.getpid(), argv=sys.argv[1:], cwd=os.getcwd(),
                  step=os.environ.get(common.ENV_STEP) == "1")

    def pytest_collection_finish(self, session):
        if session.items and not self.collected:
            self.collected = True
            self._log(ev="collected", ids=[i.nodeid for i in session.items])

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        if not self.collected:
            self.collected = True
            self._log(ev="collected", ids=list(ids))

    def pytest_runtest_logstart(self, nodeid, location):
        self._log(ev="start", id=nodeid, dir=common.test_dir_name(nodeid))

    def pytest_runtest_logreport(self, report):
        if self.rec is not None:
            try:
                self.rec.on_report(report)
            except Exception:
                pass
        if self.is_worker:
            return
        rec = dict(ev="report", id=report.nodeid, when=report.when, outcome=report.outcome,
                   dur=round(report.duration, 3), w=_worker_of(report))
        if report.failed:
            rec["err"] = (getattr(report, "longreprtext", "") or str(report.longrepr))[-8000:]
        elif report.skipped:
            lr = report.longrepr
            rec["msg"] = str(lr[2] if isinstance(lr, tuple) and len(lr) == 3 else lr)[:500]
        self._log(**rec)

    def pytest_sessionfinish(self, session, exitstatus):
        self._log(ev="end", exit=int(exitstatus))
        if self.rec is not None:
            self.rec.close()

    # ------------------------------------------------------------ per test
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        if self.rec is not None:
            try:
                self.rec.begin(item)
            except Exception as e:
                sys.stderr.write(f"testviewer: could not record {item.nodeid}: {e}\n")
        try:
            yield
        finally:
            if self.rec is not None:
                self.rec.end()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        if self.rec is not None:
            self.rec.set_phase("call")
        yield

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_teardown(self, item, nextitem):
        if self.rec is not None:
            self.rec.set_phase("teardown")
        yield


def register(config) -> None:
    """Called from tests/conftest.py's pytest_configure."""
    run_dir = os.environ.get(common.ENV_RUN)
    if not run_dir or config.pluginmanager.has_plugin("fishbot-testviewer"):
        return
    os.makedirs(run_dir, exist_ok=True)
    config.pluginmanager.register(ViewerPlugin(config, run_dir), "fishbot-testviewer")
