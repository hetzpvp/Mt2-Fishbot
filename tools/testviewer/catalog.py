"""
What the tests are, read from their source (no test is run): every test with
its docstring, what it checks (its assertions, also those in helper
functions it calls), what it runs against (simulation, fixture images, the
stub screens, real clients, the GUI) and findings that suggest a weak test.

Runtime findings (``runtime_findings``) come from recorded runs: a test that
passed without running a single check, assertions that never ran, a
simulation test whose bot sent no input, results that differ between runs.
"""

from __future__ import annotations

import ast
import glob
import os
from typing import Dict, List, Optional

from . import common

# Names that mean "this test drives a simulated game window"
SIM_NAMES = {"JigsawGame", "FishingGame", "FishingDesktop", "Rig", "bench", "quick_game", "realistic_game",
             "realistic_config", "make_bot", "Desktop", "SimRig", "GameMouse", "run_sim", "play"}
STUB_NAMES = {"SimScreen", "InventoryScreen", "FakeMouse", "FakeWindowManager"}
TRUTHY = {"assertTrue", "assertFalse", "assertIsNotNone", "assertIsNone"}
NOT_ASSERTS = {"assert_called", "assert_not_called"}   # mocks: still checks
SEVERITY = {"high": 0, "medium": 1, "low": 2, "info": 3}
GUI_MODULES = {"qt_gui", "PySide6", "help_visuals", "wizard", "debug_ui", "wizard_tutorials"}
JIGSAW_NAMES = {"JigsawGame", "JigsawBot", "JigsawDetector", "Rig"}

# What a test runs against, in the order the dashboard lists them. A test
# belongs to the first category its kinds match.
CATEGORIES = [
    dict(id="real-client", label="Real Metin2 clients",
         about="The bots against real game clients of the local test rig (hidden displays)."),
    dict(id="sim-fishing", label="Fishing simulations",
         about="Whole fishing sessions against the simulated game window, in real time."),
    dict(id="sim-jigsaw", label="Jigsaw simulations",
         about="The jigsaw bot against simulated event windows (boards, crates, dialogs)."),
    dict(id="fixture", label="Real pictures",
         about="Detection on screenshots and recordings of real clients (tests/fixtures)."),
    dict(id="stub-screen", label="Bot on drawn screens",
         about="Bot routines against small drawn screens and fake input (tests/_stubs.py)."),
    dict(id="gui", label="GUI",
         about="The Qt window, wizards and dialogs, offscreen."),
    dict(id="logic", label="Logic",
         about="Calculations, settings, files: no screen involved."),
    dict(id="os", label="OS layer",
         about="Real windows, focus and input on this machine (only with --os)."),
]


def category_of(kinds, file: str, used: set) -> str:
    if "real-client" in kinds:
        return "real-client"
    if "os" in kinds:
        return "os"
    if "sim" in kinds:
        jig = used & JIGSAW_NAMES or "jigsaw" in file or "puzzle" in file
        return "sim-jigsaw" if jig else "sim-fishing"
    for c in ("fixture", "stub-screen", "gui"):
        if c in kinds:
            return c
    return "logic"

_cache: Dict[str, tuple] = {}


def _src(lines: List[str], node) -> str:
    try:
        return lines[node.lineno - 1].strip()[:240]
    except (IndexError, AttributeError):
        return ""


def _names(node) -> set:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and "fixtures" in n.value:
            out.add("<fixtures>")
    return out


def _assert_kind(call: ast.Call) -> Optional[str]:
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
    if not name:
        return None
    if name.startswith("assert") or name == "fail" or name in NOT_ASSERTS:
        return name
    if name == "raises" and isinstance(f, ast.Attribute) and getattr(f.value, "id", None) == "pytest":
        return "pytest.raises"
    if name == "fail" and isinstance(f, ast.Attribute) and getattr(f.value, "id", None) == "pytest":
        return "pytest.fail"
    return None


class _Checks(ast.NodeVisitor):
    """Assertions in a function body, with their loop depth; calls by name."""

    def __init__(self, lines):
        self.lines = lines
        self.asserts = []
        self.calls = set()
        self.loop = 0
        self.depth = 0
        self.trap = 0

    def visit_FunctionDef(self, node):
        if self.depth:            # a nested def: its checks run when it is called
            self.calls.add(node.name)
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def _loop(self, node):
        self.loop += 1
        self.generic_visit(node)
        self.loop -= 1

    visit_For = visit_While = visit_comprehension = _loop

    def visit_Lambda(self, node):
        # lambda: self.fail("...") replaces something that must not be called
        self.trap += 1
        self.generic_visit(node)
        self.trap -= 1

    def visit_Assert(self, node):
        test = node.test
        truthy = not isinstance(test, (ast.Compare, ast.BoolOp)) or (
            isinstance(test, ast.UnaryOp) and not isinstance(test.operand, ast.Compare))
        self.asserts.append(dict(line=node.lineno, kind="assert", code=_src(self.lines, node),
                                 loop=self.loop > 0, truthy=truthy))
        self.generic_visit(node)

    def visit_Call(self, node):
        kind = _assert_kind(node)
        if kind:
            self.asserts.append(dict(line=node.lineno, kind=kind, code=_src(self.lines, node),
                                     loop=self.loop > 0, truthy=kind in TRUTHY, trap=self.trap > 0))
        f = node.func
        if isinstance(f, ast.Name):
            self.calls.add(f.id)
        elif isinstance(f, ast.Attribute):
            self.calls.add(f.attr)
        self.generic_visit(node)


def _skip_marker(fn) -> Optional[str]:
    for d in fn.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        text = ast.unparse(target)
        if text in ("unittest.skip", "pytest.mark.skip", "skip"):
            return ast.unparse(d)
    return None


def scan_file(path: str) -> dict:
    """{"doc", "kinds", "tests": [...]} for one test module."""
    rel = os.path.relpath(path, common.ROOT).replace(os.sep, "/")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    lines = text.splitlines()
    tree = ast.parse(text)
    imports = set()
    gui_names = {"QApplication", "QTest"}          # names that stand for the GUI in this module
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imports.update(a.name.split(".")[0] for a in n.names)
            gui_names.update((a.asname or a.name.split(".")[0]) for a in n.names
                             if a.name.split(".")[0] in GUI_MODULES)
        elif isinstance(n, ast.ImportFrom) and n.module:
            imports.add(n.module.split(".")[0])
            if n.module.split(".")[0] in GUI_MODULES:
                gui_names.update(a.asname or a.name for a in n.names)
    instance = None
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "INSTANCE" for t in n.targets) \
                and isinstance(n.value, ast.Constant):
            instance = n.value.value
    fixture_consts = set()
    for n in tree.body:
        if isinstance(n, ast.Assign) and "<fixtures>" in _names(n.value):
            fixture_consts.update(t.id for t in n.targets if isinstance(t, ast.Name))

    # Helpers: module functions and methods that are not tests
    helpers: Dict[str, dict] = {}

    def helper(fn, owner=None):
        c = _Checks(lines)
        for stmt in fn.body:
            c.visit(stmt)
        helpers.setdefault(fn.name, dict(asserts=c.asserts, calls=c.calls, names=_names(fn),
                                         line=fn.lineno, owner=owner))

    classes = []
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("test"):
            helper(n)
        elif isinstance(n, ast.ClassDef):
            classes.append(n)
            for m in n.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("test"):
                    helper(m, n.name)

    def via_helpers(calls, seen, depth=0):
        """Assertions reached through helpers called by name (3 levels)."""
        out, names = [], set()
        for name in sorted(calls):
            h = helpers.get(name)
            if h is None or name in seen or depth > 2:
                continue
            seen.add(name)
            names |= h["names"]
            if h["asserts"]:
                out.append(dict(name=name, line=h["line"], n=len(h["asserts"]),
                                truthy=all(a["truthy"] for a in h["asserts"]),
                                trap=all(a.get("trap") for a in h["asserts"])))
            sub, subnames = via_helpers(h["calls"], seen, depth + 1)
            out += sub
            names |= subnames
        return out, names

    mod_kinds = set()
    if rel.startswith("tests/realclient/"):
        mod_kinds.add("real-client")
    elif rel.startswith("tests/os_layer/"):
        mod_kinds.add("os")

    tests = []

    def add_test(fn, cls=None):
        c = _Checks(lines)
        for stmt in fn.body:
            c.visit(stmt)
        names = _names(fn)
        setup_names = set()
        if cls is not None:
            for m in cls.body:
                if isinstance(m, ast.FunctionDef) and m.name in ("setUp", "setUpClass"):
                    setup_names |= _names(m)
                    c.calls |= {x for x in _Checks_calls(m)}
        helper_asserts, helper_names = via_helpers(c.calls, set())
        used = names | setup_names | helper_names
        kinds = set(mod_kinds)
        if "minigame_sim" in imports and used & SIM_NAMES or used & {"JigsawGame", "FishingGame",
                                                                     "FishingDesktop"}:
            kinds.add("sim")
        if "<fixtures>" in used or used & fixture_consts:
            kinds.add("fixture")
        if used & STUB_NAMES:
            kinds.add("stub-screen")
        if used & gui_names:
            kinds.add("gui")
        if not kinds:
            kinds.add("logic")
        doc = ast.get_docstring(fn)
        cdoc = ast.get_docstring(cls) if cls is not None else None
        nodeid = f"{rel}::{cls.name}::{fn.name}" if cls is not None else f"{rel}::{fn.name}"
        t = dict(nodeid=nodeid, file=rel, name=fn.name, cls=cls.name if cls is not None else None,
                 line=fn.lineno, end=getattr(fn, "end_lineno", fn.lineno), doc=doc, class_doc=cdoc,
                 asserts=c.asserts, helpers=helper_asserts, kinds=sorted(kinds),
                 subtests="subTest" in names, skip=_skip_marker(fn),
                 category=category_of(kinds, rel, used), instance=instance)
        t["findings"] = static_findings(t)
        tests.append(t)

    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
            add_test(n)
        elif isinstance(n, ast.ClassDef):
            for m in n.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test"):
                    add_test(m, n)
    return dict(file=rel, doc=ast.get_docstring(tree), kinds=sorted(mod_kinds), tests=tests, instance=instance)


def _Checks_calls(fn) -> set:
    out = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else "")
    return out


def static_findings(t: dict) -> List[dict]:
    out = []
    direct, helpers = t["asserts"], t["helpers"]
    if t.get("skip"):
        out.append(dict(sev="medium", code="always-skipped", text=f"always skipped ({t['skip']})"))
    if not direct and not helpers:
        out.append(dict(sev="high", code="no-assert",
                        text="no assertion in the test or in the helpers it calls: it only fails on an exception"))
        return out
    if direct and all(a["loop"] for a in direct) and not helpers:
        out.append(dict(sev="low", code="asserts-in-loop",
                        text="every assertion is inside a loop: if the loop runs zero times nothing is checked"))
    if all(a["truthy"] for a in direct) and all(h["truthy"] for h in helpers):
        out.append(dict(sev="low", code="truthy-only",
                        text="only true/false/None checks (assertTrue, assertIsNotNone, bare assert x): "
                             "a wrong value that is still truthy passes"))
    if not t.get("doc") and not t.get("class_doc"):
        out.append(dict(sev="info", code="no-doc", text="no docstring on the test or its class"))
    return out


def scan(root: Optional[str] = None) -> dict:
    """All test modules, cached by modification time."""
    root = root or common.TESTS
    files = sorted(glob.glob(os.path.join(root, "test_*.py")) + glob.glob(os.path.join(root, "*", "test_*.py")))
    out = []
    for path in files:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        hit = _cache.get(path)
        if hit is None or hit[0] != mtime:
            try:
                hit = (mtime, scan_file(path))
            except (SyntaxError, UnicodeDecodeError, OSError) as e:
                hit = (mtime, dict(file=os.path.relpath(path, common.ROOT), doc=None, kinds=[], tests=[],
                                   error=str(e)))
            _cache[path] = hit
        out.append(hit[1])
    return dict(files=out, categories=CATEGORIES)


def base_id(nodeid: str) -> str:
    """The nodeid without pytest parameters (test[a-b] -> test)."""
    return nodeid.split("[", 1)[0]


def runtime_findings(tests: Dict[str, dict], history: Dict[str, List[dict]]) -> Dict[str, List[dict]]:
    """Findings from recorded runs. ``history``: {nodeid: [summary, ...]}
    newest first (summary.json of each recorded run)."""
    out: Dict[str, List[dict]] = {}
    for nodeid, runs in history.items():
        t = tests.get(base_id(nodeid))
        found = []
        passed = [r for r in runs if r.get("outcome") == "passed"]
        outcomes = {r.get("outcome") for r in runs if not r.get("stepped")}
        if passed and all(sum((r.get("asserts") or {}).values()) == 0 for r in passed):
            checks = (t.get("asserts", []) + t.get("helpers", [])) if t else []
            if checks and all(a.get("trap") for a in checks):
                found.append(dict(sev="info", code="trap-only",
                                  text="its only checks are traps (self.fail when something is called): "
                                       "it proves that something does not happen, nothing more"))
            else:
                found.append(dict(sev="high", code="no-check-ran",
                                  text="passed without running a single check (no assertion executed)"))
        if len(outcomes & {"passed", "failed"}) == 2:
            n_fail = sum(1 for r in runs if r.get("outcome") == "failed")
            found.append(dict(sev="medium", code="flaky",
                              text=f"passed and failed in different runs ({n_fail} of {len(runs)} failed)"))
        if runs and all(r.get("outcome") == "skipped" for r in runs):
            found.append(dict(sev="info", code="skipped-in-runs",
                              text=f"skipped in every recorded run ({len(runs)})"))
        if t is not None and passed:
            if "sim" in t["kinds"] and all((r.get("counts") or {}).get("action", 0) == 0 for r in passed):
                found.append(dict(sev="medium", code="sim-no-input",
                                  text="simulation test, but the bot sent no input in any recorded run"))
            try:
                changed = os.path.getmtime(os.path.join(common.ROOT, t["file"]))
            except OSError:
                changed = 0
            hit = set()
            for r in passed:
                if r.get("started", 0) < changed:
                    continue            # recorded before the file changed: its line numbers are stale
                hit.update((r.get("lines") or {}).get(t["file"], []))
            if hit:
                never = [a for a in t["asserts"] if a["line"] not in hit]
                if never:
                    lines = ", ".join(str(a["line"]) for a in never[:8])
                    found.append(dict(sev="medium", code="assert-never-ran", lines=[a["line"] for a in never],
                                      text=f"assertion(s) at line {lines} never ran in a passing run"))
        if found:
            out[nodeid] = found
    return out
