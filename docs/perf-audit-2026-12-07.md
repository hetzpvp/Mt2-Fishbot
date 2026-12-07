# Performance audit: fishing and jigsaw, one window and several

7 December 2026. Covers everything that changed since the 18 November audit
(`docs/perf-audit-2026-11-18.md`): bite bubble and AppearWatch, dead and
grilled templates, golden tuna, late catch watch, invite and notice guards,
jigsaw auto grid, late-piece waits, grip learning. Nothing was captured from
the live desktop; the benches drive the bots against the simulators or time
functions on the recorded fixtures.

## 1. Summary

**CPU is not what limits the bot on Linux.** Four fishing bots plus the
simulator that draws their windows use 0.6 of one core. Four jigsaw bots
with the real puzzle window use about 2% of a core each. The X11 capture of a
panel is 0.11 ms, and one process can grab about 6,500 panels a second across
threads, against the ~1,000 a second that eight minigames ask for.

**With several windows, the shared mouse and keyboard limit throughput.**
`utils.input_lock` serializes every click and key:

- **Jigsaw:** each round holds the lock for 0.62 s with one window and 0.67 s
  with two. The lock is 99–100% busy from two windows on, so two windows
  open about 86–93 crates a minute against 70–74 for one, and more windows
  add nothing. About 90% of the hold is the round's own click pacing (hovers,
  presses, the game's dialogs). A focus switch adds only ~56 ms.
- **Fishing:** each game holds the lock for about 0.86 s with four windows: the
  quick skip 305 ms, the cast 273 ms and the fish clicks 82 ms each. Holds
  roughly double after a focus switch (`KEY_AFTER_SWITCH` 0.15 s and the
  flush waits before keys). Games per minute per window: 10.0 (1 window),
  10.0 (2), 7.7–8.0 (4).

The CPU work that does matter:

| Hot spot | Measured | When | Status |
| --- | --- | --- | --- |
| Golden-tuna check `quest_dialog.find` without a dialog | 31 ms at 1080p, 13 ms at 720p, 7 ms at 800×600; 25 ms of it a full-frame `np.percentile` | 2-4× per cast, plus after misses | **Fixed (A1): 2.9 / 1.3 / 0.8 ms**, same results |
| Classic bite wait, one poll | 26.5 ms before the scale is known (all ~32 scaled templates), 5.6 ms after (4-5 templates); 83% of it is `matchTemplate` | every 20 ms for the whole bite wait | **Changed (user decision): pictures on one poll in two, 14.4 / 3.5 ms** |
| Jigsaw puzzle search with a hand-set grid when the puzzle window is not found | 32 ms at 800×600, 70 ms at 720p, 246 ms at 1080p | every 2 s for the whole run | Left as is (user decision) |
| Item identify on the whole strip | 2.2 ms (early match) to 14.6 ms (88 templates) | once per game | Left alone (small) |

Measured and dropped as negligible: AppearWatch (0.25 ms per poll), the
inventory change box (0.04 ms), the adaptive search's repeated HSV (4-9 ms,
once a cast), `find_dialogs` (4-9 ms, once per board), the minigame detector
(0.4 ms per frame), the duplicate `get_geometry` per grab (0.03 ms), and a
ctypes X11 capture (python-xlib is fast enough, see above).

## 2. Tools (tools/perf)

| Script | What it measures |
| --- | --- |
| `bench_fishing.py --windows 1 2 4 8` | The realistic fishing sim on one shared desktop: games/min per window and total, hits, misses, misdirected and lost input, CPU per bot thread, input-lock busy share and waits; `--lock-sites` books each hold to the code that took it |
| `bench_jigsaw.py --windows 1 2 4` | The jigsaw sim with the bot's own timings, the real puzzle window (auto grid) and a game that reads the mouse per 60 fps frame: crates/min, placements, discards, lost clicks, lock use; `--hand-grid` for the hand-set grid case |
| `bench_detect.py` | Single recognition functions on the fixtures, at native size and resized to 720p / 1080p |
| `bench_capture.py` | X11 capture calls on a private Xvfb; `--win32-title` times the Windows render path on Windows |
| `stacks.py` | Summary of a py-spy raw profile (`py-spy record --threads --format raw`) |
| `compare.py` | Two saved result files side by side |
| `win32_area_check.py` | The Windows window-area render (cached GDI) against the full render: pixels and time; run on Windows or under Wine |
| `bench_classic_threads.py --windows 1 2 4 8` | Classic bite-wait polls on real frames with real sleeps, one thread per window: poll gap and time per poll (section 7.1) |
| `rig_timing_sweep.py fishing\|jigsaw` | The real-client rig with four clients, once per setting of the focus-switch waits: throughput and inputs sent again (section 7.5) |

`utils.input_lock` now counts wait and hold times (`stats()`, `reset_stats()`).
Each acquire costs two `perf_counter` reads; nothing is logged.

Results are saved as JSON in `dist/perf/`. py-spy is installed in `.venv` for
development only; it is not part of the build.

## 3. Baseline

Machine: Intel Core i5-10400F, 6 cores / 12 threads, Python 3.14, OpenCV 5,
`cv2.setNumThreads(1)`.

### Fishing (bench_fishing, realistic sim, 25 s warmup, then counted)

| Windows | Games/min/window | Games/min total | Lock busy | Lock wait p50 / p95 | Process CPU |
| --- | --- | --- | --- | --- | --- |
| 1 | 10.0 | 10.0 | 10% | 0 | 17% |
| 2 | 10.0 | 20.0 | 28% | 63 / 194 ms | 31% |
| 4 | 7.7–8.0 | 31–32 | 47% | 124–128 / 397–400 ms | 57–63% |

Lock holds with four windows (60 s):

| Site | Holds | Average | Total |
| --- | --- | --- | --- |
| quick skip (two Ctrl+G) | 32 | 305 ms | 9.8 s |
| fish click (urgent) | 108 | 82 ms | 8.8 s |
| bait + cast | 31 | 273 ms | 8.5 s |

py-spy, four windows: 45% of bot-thread CPU is the simulator drawing its
frames. Of the rest, `detect_window_and_fish` 18%, `_identify_item` 12%
(startup page scan and one strip read per catch), the minigame loop itself
11%, `ring_color` 3%.

### Jigsaw (bench_jigsaw, default timings)

| Windows | Crates/min/window | Crates/min total | Lock busy | Round hold |
| --- | --- | --- | --- | --- |
| 1 | 70–74 | 70–74 | 73% | 618 ms |
| 2 | 43–46 | 86–93 | 99–100% | 674 ms |

Wall time of one window's round (py-spy `--idle`): opening the crate and its
Yes 40% (hovers 11%, presses 14%, dialog wait 9%), the decision 26% (discard
17%, place 10%), the 0.15 s `jigsaw_action_delay` after the round 18%
(outside the lock), result dialog 7% (outside the lock), the piece look 4%.

## 4. Changes made

Each one is locked by tests (`tests/test_perf_2026_12.py`, and the updated
`tests/test_perf_audit_fixes.py`) and measured before and after with the
benches above.

| Change | Where | Before → after | Behavior |
| --- | --- | --- | --- |
| A1 golden-tuna check: white level from a 256-level histogram (`cv2.calcHist`, exact below 2^24 values, `np.bincount` above), stretch by a lookup table | `quest_dialog.find`, `_percentile_u8` | no dialog: 31 → 2.9 ms (1080p), 13 → 1.3 ms (720p), 7.0 → 0.8 ms (800×600) | Same results: checked on every fixture, noisy, darkened and lifted copies, and 600 random tails where numpy interpolates between two levels |
| Classic bite wait: the pictures are matched on one poll in two (`_CLASSIC_PICTURE_EVERY`); the bubble shape and appear checks still run on every poll | `wait_for_classic_fish` | 26.5 → 14.4 ms a poll before the scale is known, 5.6 → 3.5 ms after | **User decision:** a bite only the pictures see is noticed up to 20 ms later. The real-bite fixtures still pass |
| B2 late piece: between looks the mouse is lent to the windows waiting for it; each look brings the cursor back first | `JigsawBot._look_for_late_piece` | two windows, one sending its pieces 1.2 s late: **50 → 74.5 crates/min** in total | One window (nobody waiting): unchanged, 78 → 79 crates/min |
| B1 placement check: the board is read with the mouse lent; it is taken back (cursor restored) only for a retry, regrip or discard | `JigsawBot._confirm_placement`, `_lend_round_hold`, `_take_back_round_hold` | see section 5 | One window: unchanged (never lent with nobody waiting) |
| Board read full at a round's start: its result (up to 13 s) is waited for without the round's hold | `JigsawBot._play_rounds` | rare path, not benched | Same as the result after the last placement |
| B5 fishing drop: the slot is watched without the lock after the right-click that tries to open a fish (up to 1 s, all of it when the fish cannot be opened) | `FishingBot._handle_item` | see section 5 | The window is brought back to the front, and a bite that came meanwhile puts the drop aside, as at the drop's start |
| W1 Windows: `render_window_area` keeps its GDI objects per thread and copies only the rectangle asked for out of the PrintWindow render | `platforms/win32.py` | under Wine: panel 1.8 → 0.6 ms, classic strip 2.0 → 0.9 ms, dialog patch 1.4 → 0.2 ms | Same pixels as the full render's crop, also over each edge (`tools/perf/win32_area_check.py`). Real Windows not measured yet |

B1/B2 can be turned off with `jigsaw_lend_mouse_in_waits: false`, B5 with
`lend_mouse_in_waits: false` (both default on); the benches use them for the
before/after runs (`--no-lend`).

## 5. Multi-window results

Jigsaw, `bench_jigsaw.py`, 45 s after a warmup, 3 runs each (median, range),
the same code with `jigsaw_lend_mouse_in_waits` off (before) and on (after):

| Case | Windows | Before (crates/min) | After (crates/min) |
| --- | --- | --- | --- |
| Game asks "Place the piece here?", 0.15 s until a placement shows | 2 | 73.3 [69.3–73.3] | **82.6** [82.5–83.7] (+13%) |
| same | 4 | 70.6 [70.4–72.0] | **82.3** [81.0–83.7] (+17%) |
| One window sends its pieces 1.2 s late (2 runs) | 2 | 50.0 [49.3–50.6] | **74.5** [74.4–74.5] (+49%) |
| No placement dialog (the placement shows at once) | 2 | 91.5 [87.6–94.6] | 91.7 [90.6–94.6] (no change: nothing to wait for) |
| same | 4 | 94.7 [94.6–95.9] | 94.6 [93.3–95.6] |
| One window | 1 | 77.9 [77.3–78.6] | 78.6 [77.2–80.0] (never lent: nobody waits) |

In every run: 0 errors seen by the game, 0 pauses, 0 clicks in a window that
was not in front, 0 lost clicks.

Fishing drop (B5), `bench_fishing.py --lock-sites`, four windows from the
start (the startup page scan drops and opens most items), 50 s:

| | Before | After |
| --- | --- | --- |
| Drop hold, average / longest | 649 ms / 2.28 s | 259 ms / 1.20 s (+ 226 ms average after the answer) |
| Time held by drops in total | 13.0 s | 9.2 s |
| Time the other windows waited to start their drops | 17.3 s | 4.7 s |
| Lock wait, all windows, p50 / p95 | 344 / 1661 ms | 272 / 1263 ms |

Games per minute with drops moved within the run-to-run spread (four
windows from the start: 22.0 [13.0–22.0] before, 24.0 [11.0–25.0] after;
steady play: 33.5 [31.9–35.0] before, 31.5 [29.0–34.0] after, 2 runs each):
the simulated client drops 4–7 items per run, too few to show in games per
minute. Kept for the lock numbers above; 0 misdirected or lost input.

## 6. Decisions and what is left

Decided by the user on 7 December 2026:

1. Classic bite wait: pictures on one poll in two. **Done** (section 4).
2. Puzzle search with a hand-set grid: **kept at every 2 s**.
3. Jigsaw and fishing lock releases (B1, B2, the full board at a round's
   start, B5): **done** (sections 4 and 5). Moving the small checks before a
   round's hold (B3) was dropped: on Linux they are ~0.1 ms patch reads.
4. Game-facing timing constants (`KEY_AFTER_SWITCH`, `CLICK_FLUSH`,
   `KEY_FLUSH`, `jigsaw_action_delay`, jigsaw click pacing): **not now**.
   They remain the biggest lever on multi-window throughput (a jigsaw round
   is ~90% click pacing; a fishing cast and quick skip double after a focus
   switch), and each needs an in-game test.

Still to check:

- **Real Windows:** run `tools/perf/win32_area_check.py` (and a 2-4 client
  session) on a Windows PC. Under Wine the crop path is 3-8× faster, but
  Wine's PrintWindow says little about DWM's.
- **In game:** the lock releases change the order in which windows get the
  mouse. After both passes, all 1021 unit tests pass and the real-client rig
  passes 15/15 classic and 31/32 fishing and jigsaw. `test_jigsaw_grip`'s Z
  gripped by its left column fails the same way it did before these changes,
  in the grip-correction work that was already uncommitted in the tree.
  (`test_jigsaw_grip_play` once failed in the full run because the server
  left all four clients at "Logging in...". Run again on its own, it passed.)
  A session on the live client
  with 2-4 windows (jigsaw and fishing with drops) should confirm before a
  release. Look for `LOCK ... mouse lent` lines in a diagnostic log, and for
  pieces discarded as unknown after a late piece (there should be none).

## 7. Second pass: wall time, memory, 8 windows, Windows input

The first pass looked at CPU per frame and at the input lock. The second
looked at where the wall time of a game goes, at memory and start time, at
eight windows, at the diagnostic log, and at hidden per-event costs.

### 7.1 Measured, nothing to change

| What | Measured | Verdict |
| --- | --- | --- |
| One fishing window, cycle of a game (sim timeline) | cast → bite 2.05 s and the minigame 3.0 s are the game's; the bot sees a bite in 76 ms; game end → quick skip done 0.76 s (the mount animation); quick skip done → cast 0.49 s | The 0.49 s is the cast's key pauses (key set, bait key held, key gap, cast key held): game-facing timings |
| Minigame wall time | 66-70% is the 8 ms poll sleep, waiting for the fish to come into the circle; lock waits and focus switches ~5% with four windows | Set by the game |
| Program start (2.0.8 Linux binary, until its window shows) | 1.9 s (1.0-1.3 s from source) | Fine on Linux. Windows (one-file unpack + virus scan) not measurable here |
| Screen recording (diagnostics) | JPEG encode 1.6-4.4 ms a frame at 10 fps: 2-4% of a core per window | Fine |
| Diagnostic log on, four windows | process CPU 63% → 83%, games per minute within the noise | Fine |
| Classic bite wait with 1-8 windows (`bench_classic_threads.py`, real frames, real sleeps) | the poll gap stays 25 ms (known scale) / 46 ms (unknown) from 1 to 8 windows | The shared interpreter is not a limit: OpenCV releases it |
| Jigsaw: discard vs placement | 0.39 vs 0.40 of the round wall per action | Same cost: a time-weighted solver would choose the same moves |
| Windows input | `SendInput` / Interception per event, no sleep of their own | The cost is the focus-switch waits (7.3) |

### 7.2 Classic emoticon check: 376 → 103 ms per bubble

Each bubble the classic bite wait sees is checked for another emoticon
(`bite_bubble.emote_scores`): 7 sizes × 50 pictures, masked
`matchTemplate` each, **~380 ms**. The reel moment counts from the frame the
bite was seen on, so with the default 3 s delay this was hidden, but with a
short delay (it can be set down to 0.5 s) the bubble-appeared path (one
check, then the grow re-check) reeled in up to ~0.4 s late, and the grow
re-check (0.2-0.6 s) had time for one or two looks instead of about seven.

The masked TM_CCOEFF_NORMED is now worked out from its parts: the window's
masked variance is the same for all 50 pictures, so it is computed once per
size (float64), and each picture needs one unmasked correlation with a
prepared copy (centred inside the mask). **376 → 103 ms** on the rig's bite,
364 → 99 ms on Elaris' (3.7×).

Scores agree with the old ones to < 1e-4 on 234 boxes (every bubble found
on the real classic and emoticon frames, and random boxes); `other_emote`
gives the same answer on all of them. The comparison found an old bug: a
window without variance (a flat patch) made OpenCV return +inf, which
`nan_to_num` turned into 3.4e38, so that emoticon "matched" best (24 of the
old scores, on Elaris frames among others). The cyan check kept it from
vetoing real bites. Such a window now scores 0. Tests:
`tests/test_perf_2026_12.py::EmoteScoreTests`.

`tests/test_perf_audit_fixes.py` counted `cv2.matchTemplate` calls with a
stub that took no `mask=` argument: the emoticon check raised inside it and
was off in those tests. The stub now passes everything through and counts
only the bot's own picture matches.

### 7.3 Jigsaw solver table: 906 → 369 MB

Play reads two numbers per board from the 2^24 × 6 distance table: the mean
over the six pieces (`avg_distance`) and the best skip (`skip_distance`).
The cache (schema 3) now keeps just those and the actions:

| | Before (schema 2) | After (schema 3) |
| --- | --- | --- |
| Tables in memory | 906 MB | 369 MB |
| Process after loading | 962 MB peak | 449 MB |
| Cache file | 91 MB | 57 MB |
| Load | 1.27 s | 0.62 s |

The values are exactly the old ones: 0 differences in `avg_distance` /
`skip_distance` on 978,472 boards (1M random, the first and last 4096, the
full board) and in `rank_actions` on 200,000 (board, piece) pairs; the mean
is equal on all 16.7M boards. A schema 2 cache is converted on its first load
(~20 s, once; read from the file in pieces, peak 607 MB, less than a schema 2
load), and a new build saves schema 3. An older version of the program
finds a schema 3 cache unusable and builds its own (1-5 min). Tests:
`SolverBoardValueTests` (float64 and float32 tables, ties, unreachable
entries; the memory guard on a schema 2 file).

### 7.4 Eight windows: the input lock is the ceiling

| Windows | Games/min total | Lock busy |
| --- | --- | --- |
| 4 | 29-34 | 46-50% |
| 8 | 33-38 | 99% |

Above about four fishing windows nothing more is gained. At eight, the
lock is held per game for about 1.9 s; every hold starts with a focus
switch, and about half of the lock time is the switch waits
(`_ACTIVATE_SETTLE` 12 ms, `CLICK_FLUSH` 50 ms / `KEY_FLUSH` 60 ms before
a switch, `KEY_AFTER_SWITCH` 150 ms before the first key). Biggest holds:
opening a caught item 210 ms (switch + click), fish click 108 ms, cast
299 ms, quick skip 303 ms. These waits were measured on the rig (7.5).

### 7.5 Focus-switch waits on the real-client rig

`tools/perf/rig_timing_sweep.py` plays the same four-window case on the
real-client test rig (four real Metin2 clients under Wine, hidden displays)
once per setting of `KEY_FLUSH` / `KEY_AFTER_SWITCH` / `CLICK_FLUSH`. The
bot's defaults were not changed: the values were set in the sweep's process
only. Fishing ran 240 s per setting (classic quick-skip minigame, 200 worms
each), jigsaw 180 s per setting (`test_jigsaw.py`'s layout: the puzzle
somewhere else on each client, empty boards, 80 normal crates each). Each
sweep began with an uncounted 60 s run, because the first login after a cold
VM boot can hang.

| Setting (s) | Fishing games/min (4 windows) | Fishing lost input | Jigsaw crates/min (4 windows) | Jigsaw boards | Jigsaw inputs sent again |
| --- | --- | --- | --- | --- | --- |
| base 0.06 / 0.15 / 0.05 | 23.1 | 0 | 86.0 | 14 | 14 |
| half 0.03 / 0.08 / 0.025 | 22.8 | 0 | 85.5 | 17 | 7 |
| quarter 0.015 / 0.04 / 0.012 | 25.2 | 0 | 87.4 | 16 | 13 |
| zero 0 / 0 / 0 | 22.1 | 0 | 83.8 | 13 | 8 |

"Lost input" for fishing counts minigame misses, casts that brought no game,
CTRL+G sent again and the status lines that say an input was sent again: 0
at every setting. Almost all of jigsaw's inputs sent again are "The crate did
not open; clicking it again", at the base values as often as at zero: the
client sometimes ignores a crate click, and the waits do not cause it. 0
thread errors and 0 logged exceptions in all eight runs.

**On the rig, shorter waits gain nothing.** Fishing stays at 22-25 games a
minute and jigsaw at 84-87 crates a minute at every setting, within the
run-to-run noise. Four real clients do not saturate the lock the way eight
simulated windows do (7.4), and a real client's own animations and dialogs
set the pace. The rig is Wine on Linux, where input reaches the game another
way than on Windows, so this does not prove the waits can go on Windows
either. Decision 4 in section 6 stands: the constants stay as they are. Raw
results: `dist/perf/rig-timings-{fishing,jigsaw}-{base,half,quarter,zero}.json`.
