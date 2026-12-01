# Test viewer

A dashboard for looking inside the tests. It shows:

- what each test runs against: the bots' screens and the fixture pictures;
- what the bots do: every click and key, with the window position;
- what the test checks: every assertion and its values;
- which lines of the test ran.

You can step through a test one bot input or one test line at a time.
You can also flag tests that don't test what they claim.

It works for the unit tests (simulations, fixture images, logic) and the
real-client tests. It never touches the desktop. Recording is off unless you
ask for it, so normal test runs and the release flow are unchanged.

## Start it

```bash
.venv/bin/python tools/testviewer            # http://127.0.0.1:8765
```

How runs go (top bar):

- **one test at a time** (the default) runs the tests in file order in one
  process, and the page follows the test that is running ("follow
  running"). Clicking another test stops following it. Tick the box to
  follow again.
- **parallel** runs them with 8 workers: faster, but the bots compete for
  CPU, so they are not as smooth to watch.

Each category, file and test in the list has a ▶ button, and each test
also has ⏯ to step through it. **▶ Run** and **⏯ Step** in the top bar act
on the selection. **All unit tests** runs every test except the real-client
and OS-layer ones.

While you watch a running test, its windows are streamed as one picture at
about 15–20 frames a second (real clients about 10), with the bots' inputs
drawn on it. Runs that go one test at a time also store 3 frames a second
(parallel runs store 1) for replay, plus one frame before every input.

You can also record from a terminal:

```bash
.venv/bin/python tools/run_tests.py --viewer           # any run_tests.py options work
```

The dashboard lists that run with the others. Each run goes to
`~/.local/share/fishbot-testviewer/runs/<stamp>/`. The newest 10 are kept.
Set `FISHBOT_TESTVIEWER_HOME` to put them somewhere else.

## The page

- **Left: the tests**, by category: fishing simulations, jigsaw
  simulations, real pictures (fixtures), bot on drawn screens, GUI, logic,
  OS layer. Each category, then each file.
  - Each test shows this run's result.
  - The **Real clients** tab has the real-client tests, by server instance
    (classic / fish). Each module is one session: its description lists
    the four client cases. You can run a whole module, an instance, or all
    of them.
  - Your review flag, and ⚑ for findings.
  - The filter takes words and also `kind:sim`, `status:failed`,
    `flag:weak`, `has:finding` and `sev:high`.
  - The **Audit** tab lists the findings over the whole suite (see below).
- **Middle: the screens** at the selected moment.
  - Each simulated game window (W1, W2, ...) or real client window, as the
    bot saw it, about once a second and right before each input.
  - Overlays: the bot's last inputs (crosses for moves, rings for clicks,
    red when outside the window) and, dashed, the rectangle the bot read
    last.
  - Fixture tests show the picture they loaded.
  - While a run is going, the **running-now strip** shows what each worker
    is on. Click a card to watch it.
- **Right: the test.**
  - Its name, docstring and class docstring.
  - Counts: inputs sent, checks run, frames.
  - Your review: a flag and a note, saved to `tests/test_reviews.json`
    (commit it).
  - **Timeline**:
    - every event in order: test lines (▸), bot inputs, bot status lines,
      game events (cast, bite, hit, caught), fixture loads, checks
      (✓ / ✗ with the compared values), and the result;
    - the chips filter it by kind;
    - click a row to move the screens to that moment;
    - ← / → step through the events shown, and space plays them.
  - **Source**: the test module. It marks the lines that ran, the current
    line, and each check as passed (✓), failed (✗) or never ran (∅).
  - **Checks**: the assertions written in the test and in the helpers it
    calls, then the checks that ran, in order, with their values.
  - **Failure**: pytest's report.
  - **Session files** (real-client tests): start and end screenshots, the
    bot log, the diagnostic log and the final database state of the rig
    session.
  - **Run log**: the output of a run started from the dashboard.
- Links: `#run=<stamp>&test=<nodeid>&tab=source` opens one test directly.

## Step mode

**Step selected** runs one test in its own pytest process and holds it
before each step:

- **Next**: let the held step go.
- **To next check**: run until the next assertion.
- **Continue**: run freely (still recorded).
- **Pause**: hold again at the next step.
- **hold at**: choose what counts as a step: test lines (lines of the test
  function itself, not of its helpers), clicks, keys and moves. In tests
  with several bots, you can also choose which windows (W1, W2, ...).
- `n` is the keyboard shortcut for Next.

While a step is held, the clock stands still for the whole test process:
`time.time`, `time.perf_counter` and `time.monotonic` don't advance, and
`time.sleep` waits. So a simulated game doesn't run out its minigame
timer, and the bot's timeouts don't fire, however long you look at a
step. (A 20 s hold in the middle of a fishing cast still passes
`test_stock_colors`.)

Limits:

- The order in which threads run can still differ from a normal run. A
  stepped test is marked "stepped" and its result doesn't count.
- Timeouts based on `threading.Event.wait(timeout)` use the real clock.
- **Real-client tests can't be stepped live.** The game server keeps
  running during a pause, so bites and timeouts would break. Run them
  instead, then step through the recording.

## Real-client tests

- One test module is one rig session. Its four bots run in the module's
  `outcome` fixture, and each test function checks one client's outcome.
- So the session (four client windows, every bot input and status line) is
  recorded with the module's first test. The other tests of the module
  link to it ("open it" under the test name).
- **Session files** shows the rig folder of the run.

## Audit: what may be tested badly

From the source (`tools/testviewer/catalog.py`):

- **no-assert** (high): no assertion in the test or in the helpers it
  calls. It only fails on an exception.
- **always-skipped** (medium): an unconditional skip decorator.
- **asserts-in-loop** (low): every assertion is inside a loop. If the loop
  runs zero times, nothing is checked.
- **truthy-only** (low): only `assertTrue`, `assertIsNotNone` or bare
  `assert x` checks. A wrong value that is still truthy passes.
- **no-doc** (info): no docstring on the test or its class.

From the recorded runs:

- **no-check-ran** (high): the test passed without running a single
  assertion.
- **assert-never-ran** (medium): an assertion line of the test never ran
  in a passing run. Only runs recorded after the file last changed count.
- **sim-no-input** (medium): a simulation test whose bot sent no input.
- **flaky** (medium): passed in some recorded runs and failed in others.
- **trap-only** (info): no check ran because the test's only checks are
  traps: `self.fail` put in place of something that must not be called. It
  proves that something doesn't happen, and nothing more.
- **skipped-in-runs** (info): skipped in every recorded run.

Your review flags (questionable / weak / broken) are listed too.

## How it works

- `tests/conftest.py` loads the plugin only when `FISHBOT_TESTVIEWER_RUN`
  names a run folder.
- `tools/testviewer/probe.py` wraps a few classes from outside. Nothing in
  `src/` changes:
  - `Humanizer`: every bot input;
  - the simulations' `render` / `grab`, and the stub screens: what the bot
    saw;
  - the bots' status callbacks;
  - `FishingGame._emit`: game events;
  - `cv2.imread` under `tests/fixtures/`: fixture pictures;
  - `unittest.TestCase.assert*`, `mock.assert_*` and `pytest.raises`:
    checks.
- It follows the test module's own lines through `sys.monitoring`. This is
  also how bare `assert` statements are seen.
- Frames are JPEG-encoded on a thread of their own, so bots never wait for
  them.
- `tools/realclient/botrun.py` registers the client windows (read through
  X11 on the hidden display) and the rig session folder.
- `tools/testviewer/server.py`: the dashboard. It uses the standard library
  only and listens on localhost only.
- Run folder layout:
  - `tests.jsonl`: the results;
  - `t/<test>/events.jsonl`, `frames.jsonl`, `frames/*.jpg` and
    `summary.json`;
  - `live/*.json`: what each worker is doing;
  - `control.json`: the step commands.
