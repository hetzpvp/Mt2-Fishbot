"""Locks the speed-ups of the 2026-12 performance pass
(docs/perf-audit-2026-12-07.md): each one must give the same results as the
code it replaced."""

import glob
import os
import unittest

import cv2
import numpy as np

from _stubs import install, ROOT

install()

import quest_dialog  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def fixture_frames():
    for path in sorted(glob.glob(os.path.join(FIXTURES, "**", "*.png"), recursive=True)):
        frame = cv2.imread(path)
        if frame is not None and frame.ndim == 3:
            yield path, frame


class QuestPercentileTests(unittest.TestCase):
    """quest_dialog.find's HDR fallback reads the white level of every frame
    without a dialog from a histogram instead of np.percentile."""

    @staticmethod
    def reference(pix, q=99.97):
        return float(np.percentile(pix.astype(np.float32), q))

    def test_same_white_level_on_every_fixture(self):
        rng = np.random.default_rng(3)
        for path, frame in fixture_frames():
            noisy = np.clip(frame.astype(np.int16) + rng.integers(-40, 40), 0, 255).astype(np.uint8)
            for f in (frame, noisy):
                self.assertEqual(quest_dialog._percentile_u8(f[:, :, :3], 99.97), self.reference(f[:, :, :3]), path)

    def test_same_value_between_two_levels(self):
        """The bright tail around the 0.03 % boundary: numpy interpolates
        between two levels; the histogram path must round the same way."""
        rng = np.random.default_rng(7)
        between = 0
        for _ in range(600):
            n = int(rng.integers(1000, 200000))
            a = rng.integers(0, 200, n).astype(np.uint8)
            k = max(0, int(n * 0.0003) + int(rng.integers(-3, 4)))
            a[:k] = rng.integers(200, 256, k)
            rng.shuffle(a)
            ref = self.reference(a)
            between += ref != round(ref)
            self.assertEqual(quest_dialog._percentile_u8(a.reshape(1, -1), 99.97), ref)
        self.assertGreater(between, 100)

    def test_bgra_and_large_frames(self):
        rng = np.random.default_rng(5)
        bgra = rng.integers(0, 256, (300, 400, 4), dtype=np.uint8)
        self.assertEqual(quest_dialog._percentile_u8(bgra[:, :, :3], 99.97), self.reference(bgra[:, :, :3]))
        big = rng.integers(0, 256, (2900, 2000, 3), dtype=np.uint8)       # over 2**24 values: bincount path
        self.assertEqual(quest_dialog._percentile_u8(big, 99.97), self.reference(big))

    def test_find_gives_the_same_answer_as_before(self):
        """The old find (float copy + np.percentile + float stretch) against
        the new one, on every fixture and on darkened / lifted copies that
        take the stretch path."""

        def old_find(frame):
            found = quest_dialog._find(frame)
            if found is not None or frame is None or frame.ndim != 3:
                return found
            black = quest_dialog.black_level(frame)
            pix = frame[:, :, :3].astype(np.float32)
            white = float(np.percentile(pix, 99.97))
            if white - black < 60:
                return None
            if black <= quest_dialog._BLACK and white >= 250:
                return quest_dialog._find(frame, line_max=quest_dialog._LINE_MAX_BRIGHT)
            stretched = np.clip((pix - black) * (255.0 / (white - black)), 0, 255).astype(np.uint8)
            return quest_dialog._find(stretched, line_max=quest_dialog._LINE_MAX_BRIGHT)

        checked = 0
        for path, frame in fixture_frames():
            if frame.shape[0] < 200 or frame.shape[1] < 300:
                continue
            dark = (frame * 0.7).astype(np.uint8)                       # white below 250: stretched
            lifted = (40 + frame * 0.6).astype(np.uint8)                # washed out (HDR)
            for f in (frame, dark, lifted):
                self.assertEqual(repr(quest_dialog.find(f)), repr(old_find(f)), path)
                checked += 1
        self.assertGreater(checked, 30)



# ------------------------------------------------- input lock lent in waits

import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import test_jigsaw_sim as jsim  # noqa: E402
from jigsaw_bot import JigsawBot  # noqa: E402
from minigame_sim.jigsaw_game import JigsawGame, W  # noqa: E402
from utils import input_lock  # noqa: E402


class LockStatsTests(unittest.TestCase):
    def test_counts_waits_and_holds(self):
        input_lock.reset_stats()
        with input_lock:
            time.sleep(0.02)
        got = []

        def other():
            with input_lock:
                got.append(1)
        with input_lock:
            t = threading.Thread(target=other)
            t.start()
            time.sleep(0.03)
        t.join(2)
        stats = input_lock.stats()
        self.assertEqual(got, [1])
        self.assertEqual(stats["acquires"], 3)
        self.assertEqual(input_lock.acquire_count(), 3)
        self.assertGreaterEqual(stats["hold_s"], 0.05)
        self.assertEqual(len(stats["waits"]), 1)          # only the contended acquire waited
        self.assertGreaterEqual(stats["waits"][0], 0.02)
        self.assertFalse(input_lock.locked())


class JigsawLendTests(unittest.TestCase):
    """B1/B2: the board check after a placement and the wait for a late
    piece lend the mouse to the windows waiting for it; one window keeps it."""

    def setUp(self):
        JigsawBot.reset_learned_settings()
        self.addCleanup(JigsawBot.reset_learned_settings)

    def watch_board_waits(self, rig):
        seen = []
        for bot in rig.bots:
            real = bot._await_board

            def wrapped(expected, timeout, _real=real):
                seen.append(input_lock.held_by_me())
                return _real(expected, timeout)
            bot._await_board = wrapped
        return seen

    def assert_clean(self, rig):
        self.assertEqual(rig.desktop.misdirected, 0, "a click went to a window that was not in front")
        for game in rig.games:
            self.assertEqual(game.errors, [], rig.logs[-12:])
        self.assertFalse(input_lock.locked(), "input_lock left held")

    def test_one_window_keeps_the_mouse_while_the_board_shows_the_piece(self):
        game = JigsawGame(seed=41)
        rig = jsim.Rig([game])
        seen = self.watch_board_waits(rig)
        self.assertTrue(rig.run(lambda: game.placed >= 4, timeout=60), rig.logs[-12:])
        self.assert_clean(rig)
        self.assertTrue(seen)
        self.assertTrue(all(seen), "lock let go with no other window waiting")

    def test_other_windows_get_the_mouse_while_the_board_shows_the_piece(self):
        games = [JigsawGame(left=i * W, seed=42 + i, place_delay=0.1) for i in range(2)]
        rig = jsim.Rig(games)
        seen = self.watch_board_waits(rig)
        self.assertTrue(rig.run(lambda: all(g.placed >= 4 for g in games), timeout=90), rig.logs[-12:])
        self.assert_clean(rig)
        self.assertIn(False, seen, "the board wait never lent the mouse")

    def test_a_refused_placement_takes_the_mouse_back_before_its_retry(self):
        # the server refuses two placements ("busy") and hands the piece back 0.15 s later
        games = [JigsawGame(left=0, seed=44, place_dialog=True, refuse_places=2, answer_delay=0.15),
                 JigsawGame(left=W, seed=45, place_dialog=True, place_delay=0.05)]
        rig = jsim.Rig(games, {"jigsaw_max_refused_placements": 0})
        taken_back = []
        real_take = JigsawBot._take_back_round_hold

        def take_back(bot, lent, cursor_rel):
            if lent is not None:
                taken_back.append(bot.bot_id)
            return real_take(bot, lent, cursor_rel)
        JigsawBot._take_back_round_hold = take_back
        self.addCleanup(setattr, JigsawBot, "_take_back_round_hold", real_take)
        self.assertTrue(rig.run(lambda: games[0].server_refusals >= 2 and all(g.placed >= 4 for g in games),
                                timeout=90), rig.logs[-12:])
        self.assert_clean(rig)
        self.assertIn(0, taken_back, "no refused placement was retried after lending the mouse")

    def test_a_late_piece_lets_the_other_window_play(self):
        """One client sends its pieces 1.2 s after the Yes: the other window
        keeps opening crates meanwhile instead of standing still."""
        late = JigsawGame(left=0, seed=46, piece_delay=1.2)
        quick = JigsawGame(left=W, seed=47)
        rig = jsim.Rig([late, quick], {"jigsaw_late_piece_wait": 3.0})
        lent = []
        real_lend = JigsawBot._lend_round_hold

        def lend(bot, why):
            token = real_lend(bot, why)
            if token is not None and "late piece" in why:
                lent.append(bot.bot_id)
            return token
        JigsawBot._lend_round_hold = lend
        self.addCleanup(setattr, JigsawBot, "_lend_round_hold", real_lend)
        self.assertTrue(rig.run(lambda: late.opened >= 3, timeout=90), rig.logs[-12:])
        self.assert_clean(rig)
        self.assertIn(0, lent, "the late window never lent the mouse")
        self.assertGreater(quick.opened, 2 * late.opened, (quick.opened, late.opened))
        # the late pieces were still seen and played, not discarded as unknown
        self.assertFalse(any("unknown" in m.lower() and "W1" in m for m in rig.logs), rig.logs[-12:])


class DropLendTests(unittest.TestCase):
    """B5: after the right-click that tries to open a fish, the slot is
    watched without the lock when another window waits for it."""

    def test_right_click_answer_is_watched_without_the_lock(self):
        import fishing_bot
        from test_input_lock_holds import drop_game_and_config
        from minigame_sim import bench
        game, cfg = drop_game_and_config()
        game.dead_fish_chance = 0.0                 # living fish: the drop first tries to open them
        waits = []
        real = fishing_bot.FishingBot._wait_slot_answer

        def wait(bot, *a, **kw):
            waits.append(input_lock.held_by_me())
            return real(bot, *a, **kw)
        fishing_bot.FishingBot._wait_slot_answer = wait
        self.addCleanup(setattr, fishing_bot.FishingBot, "_wait_slot_answer", real)
        stop = threading.Event()

        def other_window():                         # asks for the mouse all the time, briefly
            while not stop.is_set():
                with input_lock:
                    time.sleep(0.004)
                time.sleep(0.001)
        t = threading.Thread(target=other_window, daemon=True)
        t.start()
        try:
            bot, logs = bench.run(game, cfg, games=4, timeout=120)
        finally:
            stop.set()
            t.join(2)
        self.assertGreaterEqual(game.stats["dropped"] + game.stats["opened"], 2, logs[-10:])
        self.assertIsNone(game.carrying, "item left on the cursor")
        self.assertIn(False, waits, "the right-click answer was always watched with the lock")
        self.assertFalse(input_lock.locked())



# ------------------------------------------------- classic emoticon check

import bite_bubble  # noqa: E402


def emote_scores_before(frame_bgr, x, y, w, h):
    """bite_bubble.emote_scores as it was: 50 masked matchTemplate calls per size."""
    refs = bite_bubble._load_emote_refs()
    if not refs:
        return None
    side = float(max(w, h))
    if side < 8:
        return None
    fh, fw = frame_bgr.shape[:2]
    m = 0.6 * side
    x0, y0 = max(0, int(x - m)), max(0, int(y - m))
    x1, y1 = min(fw, int(x + w + m)), min(fh, int(y + h + m))
    region = frame_bgr[y0:y1, x0:x1, :3]
    out = {}
    for f in (0.55, 0.65, 0.75, 0.87, 1.0, 1.1, 1.2):
        k = bite_bubble.EMOTE_REF_SIZE / (side * f)
        rw, rh = int(round(region.shape[1] * k)), int(round(region.shape[0] * k))
        if rw < bite_bubble.EMOTE_REF_SIZE or rh < bite_bubble.EMOTE_REF_SIZE:
            continue
        r = cv2.resize(region, (rw, rh), interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR)
        r = r.astype(np.float32)
        for n, lst in refs.items():
            best = max(float(np.nan_to_num(cv2.matchTemplate(r, ref, cv2.TM_CCOEFF_NORMED,
                                                             mask=bite_bubble._EMOTE_MASK)).max())
                       for ref in lst)
            if best > out.get(n, -1.0):
                out[n] = best
    return out or None


def classic_boxes():
    """(name, frame, box): every bubble the detector finds on the real
    classic strips and emoticon strips, and random boxes on them."""
    rng = np.random.default_rng(11)
    folders = [os.path.join(FIXTURES, "real_classic"), os.path.join(FIXTURES, "real_classic", "emotes")]
    for folder in folders:
        for path in sorted(glob.glob(os.path.join(folder, "*.png"))):
            frame = cv2.imread(path)
            if frame is None:
                continue
            h, w = frame.shape[:2]
            name = os.path.relpath(path, FIXTURES)
            for win in ((800, 600), (1024, 768)):
                found = bite_bubble.find_bite_bubble(frame, win[0], win[1], win[0] // 2 - 125)
                if found is not None:
                    yield name, frame, (found["x"], found["y"], found["w"], found["h"])
            for _ in range(3):
                side = int(rng.integers(12, max(13, min(h, w) // 3)))
                yield name, frame, (int(rng.integers(0, max(1, w - side))), int(rng.integers(0, max(1, h - side))),
                                    side, side)


class EmoteScoreTests(unittest.TestCase):
    """bite_bubble.emote_scores computes the masked TM_CCOEFF_NORMED from
    its parts instead of 350 masked matchTemplate calls."""

    # The old masked matchTemplate gave a window without variance (a flat
    # patch) +inf, which nan_to_num turned into 3.4e38: that emoticon then
    # "matched" best. The new code gives such a window 0. Old scores above 2
    # (impossible for a correlation) are that artifact and are not compared.
    ARTIFACT = 2.0

    def test_same_scores_on_every_classic_frame(self):
        checked = artifacts = 0
        for name, frame, box in classic_boxes():
            old, new = emote_scores_before(frame, *box), bite_bubble.emote_scores(frame, *box)
            self.assertEqual(old is None, new is None, name)
            if old is None:
                continue
            self.assertEqual(sorted(old), sorted(new))
            for k in old:
                self.assertLessEqual(abs(new[k]), 1.0 + 1e-6, (name, box, k, new[k]))
                if old[k] >= self.ARTIFACT:
                    artifacts += 1
                    continue
                self.assertLess(abs(old[k] - new[k]), 1e-4, (name, box, k, old[k], new[k]))
            checked += 1
        self.assertGreater(checked, 100)
        print(f"\n{checked} boxes compared; {artifacts} old scores were the flat-window artifact")

    def test_same_other_emote_answer(self):
        """other_emote (the decision the bot uses) with the old scores and
        the new: the same wherever the old scores had no artifact."""
        real = bite_bubble.emote_scores
        answers = differ = 0
        changed = []
        for name, frame, box in classic_boxes():
            new = bite_bubble.other_emote(frame, *box)[0]
            bite_bubble.emote_scores = emote_scores_before
            try:
                old, old_scores = bite_bubble.other_emote(frame, *box)
            finally:
                bite_bubble.emote_scores = real
            artifact = any(isinstance(k, int) and v >= self.ARTIFACT for k, v in (old_scores or {}).items())
            if new != old:
                changed.append((name, box, old, new, artifact))
            if not artifact:
                self.assertEqual(new, old, (name, box))
            answers += old is not None
        self.assertGreater(answers, 5)          # some bubbles are other emoticons
        print(f"\nanswers that changed (all on artifact boxes): {changed}")

    def test_the_references_themselves_and_flat_windows(self):
        refs = bite_bubble._load_emote_refs()
        rng = np.random.default_rng(2)
        for n, lst in refs.items():
            for ref in lst:
                frame = (rng.normal(128, 30, (120, 120, 3))).clip(0, 255).astype(np.uint8)
                frame[40:72, 44:76] = ref.astype(np.uint8)
                old, new = emote_scores_before(frame, 44, 40, 32, 32), bite_bubble.emote_scores(frame, 44, 40, 32, 32)
                self.assertLess(max(abs(old[k] - new[k]) for k in old), 1e-4, n)
                self.assertEqual(max(new, key=new.get), max(old, key=old.get))
        # flat: every score 0 (the old code gave 0 or the 3.4e38 artifact)
        flat = np.full((100, 100, 3), 128, np.uint8)
        self.assertTrue(all(v == 0.0 for v in bite_bubble.emote_scores(flat, 30, 30, 30, 30).values()))

    def test_faster(self):
        frame = cv2.imread(os.path.join(FIXTURES, "real_classic", "bite_1.png"))
        box = (100, 100, 36, 36)
        t = time.perf_counter()
        emote_scores_before(frame, *box)
        old = time.perf_counter() - t
        bite_bubble.emote_scores(frame, *box)
        t = time.perf_counter()
        bite_bubble.emote_scores(frame, *box)
        new = time.perf_counter() - t
        self.assertLess(new, old / 2, (old, new))



# ------------------------------------------------- jigsaw solver per-board tables

import tempfile  # noqa: E402
from unittest import mock  # noqa: E402

from jigsaw_solver import deterministic  # noqa: E402


class SolverBoardValueTests(unittest.TestCase):
    """The solver keeps per board only the mean distance and the best skip
    (schema 3); they must be exactly what avg_distance / skip_distance
    worked out from the whole table."""

    def check(self, dtype):
        rng = np.random.default_rng(4)
        boards = 5000
        table = rng.uniform(0.5, 40.0, boards * 6).astype(dtype)
        table[rng.integers(0, table.size, 2000)] = deterministic.INF          # unreachable entries
        table[rng.integers(0, table.size, 2000)] = dtype(7.25)                # ties
        old = deterministic.Deterministic()
        old.dsts = table                                                       # lookups from the table
        avg, skip = deterministic._board_values(table.reshape(boards, 6))
        for b in range(boards):
            if b == deterministic.TERMINAL_STATE:
                continue
            self.assertEqual(float(avg[b]), old.avg_distance(b), b)
            self.assertEqual(float(skip[b]), old.skip_distance(b), b)
        self.assertEqual(avg.dtype, table.dtype)
        self.assertEqual(skip.dtype, np.float64)

    def test_float64_table(self):
        self.check(np.float64)

    def test_float32_table(self):
        self.check(np.float32)

    def test_lookups_use_the_board_values_when_there_is_no_table(self):
        s = deterministic.Deterministic()
        s.avg = np.array([1.5, 2.5])
        s.skip = np.array([3.0, 4.0])
        self.assertEqual(s.avg_distance(1), 2.5)
        self.assertEqual(s.skip_distance(0), 3.0)
        self.assertEqual(s.skip_distance(deterministic.TERMINAL_STATE), 0.0)

    def test_a_schema2_cache_short_of_memory_is_kept(self):
        """The conversion of a schema 2 file goes through the same memory
        guard as a load (test_second_audit_fixes)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.npz")
            np.savez_compressed(path, dsts=np.zeros(6), actions=np.zeros(6, np.uint8))
            with mock.patch.object(deterministic.Deterministic, "_validate_cache", side_effect=MemoryError):
                with self.assertRaises(MemoryError):
                    deterministic.Deterministic().load_cache(path)
            self.assertTrue(os.path.exists(path))

    def test_a_bad_schema2_cache_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cache.npz")
            np.savez_compressed(path, dsts=np.zeros(6), actions=np.zeros(6, np.uint8))
            s = deterministic.Deterministic()
            self.assertFalse(s.load_cache(path))           # wrong shape: removed, to be built again
            self.assertIsNone(s.avg)
            self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
