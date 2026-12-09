"""Robustness audit 2026-12-07 (docs/robustness-audit-2026-12-07.md): events
the bots did not expect.

- H2: stops and self-pauses alert the player (sound, notification)
- H3: misses that are not the bait's fault are not written off as empty keys
- M2: a game Windows does not let the bot's input reach (run as administrator)
- M3: the player moving the mouse or holding Shift / Alt while the bots run
- M4: an item on the cursor when fishing starts or resumes
- M5: the armor quick skip right-clicks only a spare armor
- M6: a notification or overlay over the game would take the click

Each test fails without its fix."""

import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

from _stubs import install, ROOT

install()

TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import fishing_bot as fishing_bot_module  # noqa: E402
from fishing_bot import FishingBot  # noqa: E402
from minigame_sim import bench  # noqa: E402


def run_bot(bot, until, timeout):
    bot.running = True
    thread = threading.Thread(target=bot.play_game, daemon=True)
    thread.start()
    deadline = time.time() + timeout
    while time.time() < deadline and thread.is_alive() and not until():
        time.sleep(0.02)
    bot.stop()
    thread.join(timeout=15)
    assert not thread.is_alive(), "the bot did not stop"


# Short bites and a short bite wait: misses cost about a second each
MISS_CONFIG = {"timing_minigame_timeout": 0.8, "timing_minigame_timeout_cap": 1.2,
               "bait_keys": ["1", "2", "3"], "bait_quantity": 100}


def miss_game(**kw):
    return bench.quick_game("official", bite_delay=(0.3, 0.5), **kw)


class InputBlockedTests(unittest.TestCase):
    """M2: the game runs as administrator, the bot does not."""

    def test_fishing_does_not_start_when_windows_drops_its_input(self):
        game = bench.quick_game("official")
        bot, logs = bench.make_bot(game)
        bot.window_manager.input_blocked = lambda: True
        run_bot(bot, lambda: False, timeout=10)
        self.assertEqual(bot.stop_reason, FishingBot.STOP_INPUT_BLOCKED, logs[-5:])
        self.assertEqual(game.stats["casts"], 0)
        self.assertIn("administrator", bot.stop_message)

    def test_fishing_starts_when_input_reaches_the_game(self):
        game = bench.quick_game("official")
        bot, logs = bench.make_bot(game)
        bot.window_manager.input_blocked = lambda: False
        run_bot(bot, lambda: game.stats["games"] >= 1, timeout=30)
        self.assertGreaterEqual(game.stats["games"], 1, logs[-8:])

    def test_jigsaw_does_not_start_when_windows_drops_its_input(self):
        from test_jigsaw_sim import Rig, JigsawGame
        game = JigsawGame()
        rig = Rig([game])
        rig.bots[0].window_manager.input_blocked = lambda: True
        rig.run(lambda: False, timeout=5)
        self.assertEqual(rig.bots[0].stop_reason, "input_blocked", rig.logs[-5:])
        self.assertEqual(game.opened, 0)


class MissesNotFromBaitTests(unittest.TestCase):
    """H3: a run of misses written off as an empty key, key after key, until
    a false "bait used up"."""

    def test_character_moved_away_is_not_written_off(self):
        game = miss_game(casts_stop_after=3, stop_moves_world=True)
        bot, logs = bench.make_bot(game, MISS_CONFIG)
        key_before = None

        def until():
            nonlocal key_before
            if key_before is None and game.stats["games"] >= 1:
                key_before = bot.get_bait_key(bot.bait_counter)
            return not bot.running and bot.stop_reason is not None

        run_bot(bot, until, timeout=60)
        self.assertEqual(bot.stop_reason, FishingBot.STOP_CHARACTER_MOVED, logs[-6:])
        self.assertEqual(bot.get_bait_key(bot.bait_counter), "1", "a bait key was written off")
        self.assertGreaterEqual(game.stats["casts_unanswered"], 5)

    def test_casts_that_stop_working_cost_one_key_at_most(self):
        # The chat box left open: nothing changes on screen, no cast works.
        game = miss_game(casts_stop_after=3)
        bot, logs = bench.make_bot(game, MISS_CONFIG)
        run_bot(bot, lambda: not bot.running and bot.stop_reason is not None, timeout=90)
        self.assertEqual(bot.stop_reason, FishingBot.STOP_NOT_THE_BAIT, logs[-6:])
        # key 1 was written off, key 2 was not: the bot did not go on to key 3
        self.assertEqual(bot.get_bait_key(bot.bait_counter), "2", logs[-6:])
        self.assertGreater(bot.bait_counter, 0)

    def test_a_key_written_off_with_bait_left_is_tried_again_at_the_end(self):
        bot = FishingBot.__new__(FishingBot)
        bot.config = {"bait_quantity": 100}
        bot.bait_keys = ["1", "2"]
        bot.bot_id, bot.diag_tag, bot.hits, bot.total_games = 0, "W1", 0, 0
        bot.on_status_update = bot.on_bait_update = bot.on_stats_update = None
        bot._written_off_keys, bot._retrying_keys = [], False
        bot._bite_since_write_off = True
        bot.bait_counter = 160          # key 1, 60 bait counted on it
        bot.adjust_bait_tier()          # (lag) key 1 written off with 60 left
        self.assertEqual(bot.get_bait_key(bot.bait_counter), "2")
        bot.bait_counter = 3            # key 2 used up to its last few
        bot.adjust_bait_tier()          # key 2 empty: every key counted empty
        self.assertEqual(bot.get_bait_key(bot.bait_counter), "1", "key 1 not tried again")
        self.assertEqual(bot.bait_counter, 160)
        bot.adjust_bait_tier()          # key 1 really empty now
        self.assertEqual(bot.bait_counter, 0)

    def test_a_really_empty_last_key_is_tried_again_only_briefly(self):
        # Real-client rig 2026-12-07: one key, 2 real bait but 200 counted.
        # The retry of the written-off key took another full run of 5
        # misses (with growing waits, a minute in the game) before the bot
        # reported the bait used up.
        game = miss_game(casts_stop_after=2)
        bot, logs = bench.make_bot(game, MISS_CONFIG)
        bot.bait_keys, bot.bait_counter = ["1"], 100     # one key, 100 bait counted
        run_bot(bot, lambda: not bot.running and bot.stop_reason is not None, timeout=90)
        self.assertEqual(bot.stop_reason, FishingBot.STOP_BAIT_DEPLETED, logs[-6:])
        self.assertTrue(any("again before stopping" in str(m) for m in logs), "the key was not tried again")
        self.assertEqual(game.stats["casts_unanswered"], 5 + 2, logs[-8:])     # was 5 + 5

    def test_bait_running_out_key_by_key_still_moves_on(self):
        # A key that runs out after bites, then a full one: the usual case
        bot = FishingBot.__new__(FishingBot)
        bot.config = {"bait_quantity": 100}
        bot.bait_keys = ["1", "2", "3"]
        bot.bot_id, bot.diag_tag = 0, "W1"
        bot._scene_at_bite = None
        bot._bite_since_write_off = True
        bot._retrying_keys = False
        bot.bait_counter = 250
        bot.consecutive_failures = 5
        bot._last_written_off_key = None
        stops = []
        bot._stop_bot = lambda reason, msg=None: stops.append(reason)
        self.assertFalse(bot._misses_not_from_bait(5, "Minigame not detected"))
        bot._bite_since_write_off = False      # key 1 written off, no bite since
        self.assertTrue(bot._misses_not_from_bait(5, "Minigame not detected"))
        self.assertEqual(stops, [FishingBot.STOP_NOT_THE_BAIT])


if __name__ == "__main__":
    unittest.main()


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtWidgets import QApplication  # noqa: E402
    HAS_QT = True
except Exception:  # pragma: no cover
    HAS_QT = False


@unittest.skipUnless(HAS_QT, "PySide6 is not installed")
class ProblemAlertTests(unittest.TestCase):
    """H2: a window that stops or pauses itself on a problem alerts the
    player; before, only "all windows out of bait" made a sound."""

    @classmethod
    def setUpClass(cls):
        from test_gui_smoke import GuiFixture
        cls.Fixture = GuiFixture
        GuiFixture.setUpClass()

    def setUp(self):
        self.fx = self.Fixture("run")
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.w = self.fx._window()
        self.alerts = []
        self.w.alert_problem = lambda bot_id, text: self.alerts.append((bot_id, text))

    def stop(self, reason, message="something went wrong"):
        bot = types.SimpleNamespace(stop_reason=reason, stop_message=message)
        self.w.bots[0] = bot
        self.w._on_bot_stopped_ui(0, bot)

    def test_a_problem_stop_alerts(self):
        self.stop(FishingBot.STOP_DROP_FAILING, "Drops keep failing")
        self.assertEqual(self.alerts, [(0, "Drops keep failing")])

    def test_a_manual_stop_or_the_bait_running_out_does_not(self):
        self.stop(FishingBot.STOP_MANUAL)
        self.stop(FishingBot.STOP_BAIT_DEPLETED)
        self.assertEqual(self.alerts, [])

    def test_the_alert_sounds_once_for_windows_stopping_together(self):
        w = self.fx._window()
        w.config["problem_alert"] = True
        with mock.patch("qt_gui.play_problem_beep") as beep, \
                mock.patch("qt_gui.threading.Thread") as thread:
            w.alert_problem(0, "a")
            w.alert_problem(1, "b")
        self.assertEqual(thread.call_count, 1)
        self.assertIs(thread.call_args.kwargs["target"], beep)
        w.config["problem_alert"] = False
        with mock.patch("qt_gui.threading.Thread") as thread:
            w._last_problem_alert = -1e9
            w.alert_problem(0, "c")
        thread.assert_not_called()

    def test_a_jigsaw_window_pausing_itself_reports_it(self):
        from test_jigsaw_sim import Rig, JigsawGame
        rig = Rig([JigsawGame()])
        bot = rig.bots[0]
        seen = []
        bot.on_problem = seen.append
        bot._pause("puzzle window not found")
        self.assertEqual(len(seen), 1)
        self.assertIn("puzzle window not found", seen[0])
        bot._on_f5_pressed(False)
        bot._on_f5_pressed(True)            # F5 is the player's own pause: no alert
        self.assertEqual(len(seen), 1)


class FakeMouse:
    """A cursor the test can move like a player's hand. ``lag``: position()
    reports the place before the last move (an absolute move that arrives a
    moment later); ``scale``: reports positions scaled (a display scale)."""
    name = "fake"

    def __init__(self, lag=False, scale=1.0):
        self.pos = (0, 0)
        self.prev = (0, 0)
        self.lag, self.scale = lag, scale
        self.clicks = []

    def move_to(self, x, y):
        self.prev, self.pos = self.pos, (int(x), int(y))

    def position(self):
        p = self.prev if self.lag else self.pos
        return (int(p[0] * self.scale), int(p[1] * self.scale))

    def click(self, button="left"):
        self.clicks.append(self.pos)

    def mouse_down(self, button="left"):
        self.clicks.append(self.pos)

    def mouse_up(self, button="left"):
        pass


class PlayersHandTests(unittest.TestCase):
    """M3: a click sent while the player moves the mouse landed where the
    player's cursor was (the world: the character walks off; the jigsaw: the
    wrong cell)."""

    def setUp(self):
        import humanize
        self.humanize = humanize
        self.took = []
        humanize.set_user_input_hook(self.took.append)
        humanize.CHECK_USER_INPUT = True
        humanize.forget_cursor()
        self.addCleanup(humanize.set_user_input_hook, None)
        self.addCleanup(humanize.forget_cursor)

    def human(self, mouse):
        return self.humanize.Humanizer(enabled=False, mouse_backend=mouse)

    def test_a_bump_is_put_right_without_a_pause(self):
        # The user (2026-12-07): a little bump of the mouse must not pause
        # the bots; only using the mouse for about 2 seconds does.
        mouse = FakeMouse()
        h = self.human(mouse)
        h.move_to(100, 100)
        mouse.pos = (400, 300)          # the desk knocked: the cursor jumps once, then stays
        h.click()
        self.assertEqual(mouse.clicks, [(100, 100)], "the click did not go where the bot aimed")
        self.assertEqual(self.took, [], "a bump paused the bots")
        mouse.pos = (130, 90)           # a bump before a move
        h.move_to(200, 200)
        h.click()
        self.assertEqual(mouse.clicks, [(100, 100), (200, 200)])
        self.assertEqual(self.took, [])

    def test_no_click_while_the_player_keeps_moving_the_mouse(self):
        class Busy(FakeMouse):
            def position(self):
                self.pos = (self.pos[0] + 20, self.pos[1])      # moves on all the time
                return self.pos
        mouse = Busy()
        h = self.human(mouse)
        h._move(100, 100)
        start = time.perf_counter()
        with mock.patch.object(self.humanize, "USER_ACTIVE_TIME", 0.6):
            h.click()
        self.assertEqual(mouse.clicks, [])
        self.assertEqual(len(self.took), 1, "using the mouse did not pause the bots")
        self.assertGreaterEqual(time.perf_counter() - start, 0.55, "paused before the hand had used it long")

    def test_mouse_use_in_bursts_adds_up(self):
        # Moves 0.4 s apart: each burst alone looks like a bump (the cursor
        # stops), together they are someone using the mouse.
        mouse = FakeMouse()
        h = self.human(mouse)
        stop = threading.Event()

        def hand():
            x = 0
            while not stop.is_set():
                x = (x + 37) % 600
                mouse.pos = (x, 500)
                time.sleep(0.4)
        threading.Thread(target=hand, daemon=True).start()
        self.addCleanup(stop.set)
        deadline = time.perf_counter() + 5
        with mock.patch.object(self.humanize, "USER_ACTIVE_TIME", 1.0):
            while not self.took and time.perf_counter() < deadline:
                h.move_to(100, 100)
                h.click()
                time.sleep(0.1)
        stop.set()
        self.assertTrue(self.took, "bursts of mouse use never paused the bots")
        self.assertTrue(all(c == (100, 100) for c in mouse.clicks), mouse.clicks)

    def test_the_bots_own_moves_never_count_as_the_players(self):
        for mouse in (FakeMouse(), FakeMouse(lag=True), FakeMouse(scale=1.25)):
            self.humanize.forget_cursor()
            h = self.human(mouse)
            for x, y in ((100, 100), (300, 200), (50, 400), (52, 401)):
                h.move_to(x, y)
                h.click()
            h.glide_to(500, 500, 0.02)
            h.click()
            self.assertEqual(self.took, [], f"lag={mouse.lag} scale={mouse.scale}")
            self.assertEqual(len(mouse.clicks), 5)

    def test_a_cursor_moved_while_paused_is_fine_after_the_resume(self):
        mouse = FakeMouse()
        h = self.human(mouse)
        h.move_to(100, 100)
        mouse.pos = (700, 500)          # the player used the mouse while paused
        self.humanize.forget_cursor()   # the resume
        h.move_to(120, 120)
        h.click()
        self.assertEqual(self.took, [])

    def test_a_click_waits_for_the_player_to_let_go_of_shift(self):
        mouse = FakeMouse()
        h = self.human(mouse)
        h.move_to(100, 100)
        until = time.perf_counter() + 0.15
        with mock.patch.object(self.humanize, "_modifiers_held",
                               lambda: {"shift"} if time.perf_counter() < until else set()):
            h.click()
        self.assertGreaterEqual(time.perf_counter(), until)
        self.assertEqual(mouse.clicks, [(100, 100)])
        self.assertEqual(self.took, [])

    def test_no_click_while_shift_stays_held(self):
        mouse = FakeMouse()
        h = self.human(mouse)
        h.move_to(100, 100)
        with mock.patch.object(self.humanize, "MODIFIER_WAIT", 0.1), \
                mock.patch.object(self.humanize, "_modifiers_held", lambda: {"shift"}):
            h.click()
        self.assertEqual(mouse.clicks, [])
        self.assertEqual(len(self.took), 1)

    def test_the_setting_turns_it_off(self):
        self.humanize.CHECK_USER_INPUT = False
        self.addCleanup(setattr, self.humanize, "CHECK_USER_INPUT", True)
        mouse = FakeMouse()
        h = self.human(mouse)
        h.move_to(100, 100)
        mouse.pos = (400, 300)
        h.click()
        self.assertEqual(mouse.clicks, [(400, 300)])
        self.assertEqual(self.took, [])

    def test_fishing_pauses_when_the_player_moves_the_mouse(self):
        game = bench.quick_game("official")
        bot, logs = bench.make_bot(game)
        moved = threading.Event()

        def player_took_mouse(why):
            bot.paused = True
            moved.set()
        self.humanize.set_user_input_hook(player_took_mouse)

        def hand():
            deadline = time.time() + 40
            while game.stats["games"] < 1 and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(0.3)
            x = 5
            while not moved.is_set() and time.time() < deadline + 20:
                x = 5 + (x + 3) % 40
                bot.mouse_backend.pos = (x, 5)   # the player uses the mouse
                time.sleep(0.1)
        threading.Thread(target=hand, daemon=True).start()
        run_bot(bot, lambda: moved.is_set() and bot.paused, timeout=60)
        self.assertTrue(moved.is_set(), logs[-8:])
        self.assertEqual(game.stats["walks"], 0, "a click went where the player's cursor was")
        self.assertEqual(game.stats["stray_clicks"], 0)

    def test_jigsaw_pauses_when_the_player_moves_the_mouse(self):
        from test_jigsaw_sim import Rig, JigsawGame
        game = JigsawGame()
        rig = Rig([game])
        bot = rig.bots[0]
        self.humanize.set_user_input_hook(lambda why: bot._on_f5_pressed(True))

        def hand():
            deadline = time.time() + 40
            while game.opened < 2 and time.time() < deadline:
                time.sleep(0.02)
            x = 750
            while not bot.paused and time.time() < deadline + 20:
                x = 750 + (x + 3) % 40
                rig.desktop.pos = (x, 590)      # the player uses the mouse
                time.sleep(0.1)
        threading.Thread(target=hand, daemon=True).start()
        rig.run(lambda: bot.paused, timeout=60)
        self.assertTrue(bot.paused, rig.logs[-8:])
        self.assertEqual(game.errors, [], rig.logs[-8:])


class ItemOnCursorTests(unittest.TestCase):
    """M4: an item the player left on the cursor went wherever the bot's
    first click was (another item's slot, the ground)."""

    def hold_item(self, game):
        name = game._item_names[0]
        game.pages[game.page][5] = name
        game.carrying = (game.page, 5, name)
        return name

    def test_fishing_does_not_start_with_an_item_on_the_cursor(self):
        game = bench.quick_game("official")
        self.hold_item(game)
        bot, logs = bench.make_bot(game, {"auto_fish_handling": True})
        run_bot(bot, lambda: not bot.running and bot.stop_reason is not None, timeout=20)
        self.assertEqual(bot.stop_reason, FishingBot.STOP_HELD_ITEM, logs[-6:])
        self.assertEqual(game.stats["casts"], 0)
        self.assertIsNotNone(game.carrying, "the held item was put somewhere")

    def test_fishing_starts_with_nothing_on_the_cursor(self):
        game = bench.quick_game("official")
        bot, logs = bench.make_bot(game)
        run_bot(bot, lambda: game.stats["games"] >= 1, timeout=30)
        self.assertNotEqual(bot.stop_reason, FishingBot.STOP_HELD_ITEM, logs[-6:])
        self.assertGreaterEqual(game.stats["games"], 1, logs[-6:])

    def test_fishing_stops_at_the_resume_with_an_item_on_the_cursor(self):
        game = bench.quick_game("official")
        bot, logs = bench.make_bot(game)
        state = {"paused": False}

        def player():
            deadline = time.time() + 40
            while game.stats["games"] < 1 and time.time() < deadline:
                time.sleep(0.05)
            bot.paused = True
            time.sleep(0.5)
            with game.lock:
                self.hold_item(game)    # the player picks an item up while paused
            state["paused"] = True
            bot.paused = False
        threading.Thread(target=player, daemon=True).start()
        run_bot(bot, lambda: not bot.running and bot.stop_reason is not None, timeout=60)
        self.assertTrue(state["paused"], logs[-6:])
        self.assertEqual(bot.stop_reason, FishingBot.STOP_HELD_ITEM, logs[-6:])
        self.assertIsNotNone(game.carrying)


class ArmorSlotTests(unittest.TestCase):
    """M5: the armor quick skip right-clicked whatever lay at the spare
    armor's position (a potion drunk, a fish opened, every cast)."""

    def _bot(self, item=None):
        import glob
        import cv2
        import numpy as np
        from _stubs import InventoryScreen
        from test_fishing_bot import make_inventory_bot
        screen = InventoryScreen()
        slot = 7
        if item == "fish":
            path = sorted(glob.glob(os.path.join(ROOT, "assets", "fishing", "*_living.jpg")))[0]
            screen.pages[0][slot] = cv2.resize(cv2.imread(path), (32, 32))
        elif item == "armor":
            img = np.zeros((32, 32, 3), np.uint8)       # an icon the bot has no template for
            img[:] = (40, 90, 160)
            cv2.rectangle(img, (6, 3), (25, 28), (200, 200, 210), -1)
            cv2.line(img, (8, 6), (23, 26), (20, 20, 120), 2)
            screen.pages[0][slot] = img
        armor = screen.slot_center(slot)
        bot, mouse, logs = make_inventory_bot(screen, {
            "quick_skip_mode": "armor", "armor_slot_pos": list(armor), "armor_slot_page": 1,
            "adaptive_recast_wait": False, "timing_recast_wait": 0.05})
        bot._current_inv_page = 0
        return bot, screen, logs, armor

    def right_clicks(self, screen):
        return [pos for pos, button in screen.clicks if button == "right"]

    def test_the_spare_armor_is_right_clicked(self):
        bot, screen, logs, armor = self._bot("armor")
        self.assertTrue(bot._armor_quickskip(), logs[-4:])
        self.assertEqual(self.right_clicks(screen), [armor])

    def test_an_empty_armor_slot_is_not_right_clicked(self):
        bot, screen, logs, armor = self._bot(None)
        self.assertFalse(bot._armor_quickskip())
        self.assertFalse(bot._armor_quickskip())
        self.assertEqual(self.right_clicks(screen), [])
        self.assertEqual(sum("not at its position" in m for m in logs), 1, logs[-4:])   # said once

    def test_a_fish_in_the_armor_slot_is_not_right_clicked(self):
        bot, screen, logs, armor = self._bot("fish")
        self.assertFalse(bot._armor_quickskip())
        self.assertEqual(self.right_clicks(screen), [])


class CoveredClickTests(unittest.TestCase):
    """M6: a Windows notification or an overlay over the game took the click,
    though the game was the foreground window."""

    def setUp(self):
        import humanize
        self.humanize = humanize
        humanize.forget_cursor()
        self.addCleanup(humanize.forget_cursor)

    def human(self, cover):
        mouse = FakeMouse()
        h = self.humanize.Humanizer(enabled=False, mouse_backend=mouse)
        h.cover_check = cover
        self.covered = []
        h.on_covered = self.covered.append
        return h, mouse

    def test_a_click_waits_for_a_notification_to_go(self):
        until = time.perf_counter() + 0.3
        h, mouse = self.human(lambda x, y: "New message" if time.perf_counter() < until else None)
        h.move_to(700, 500)
        h.click()
        self.assertEqual(mouse.clicks, [(700, 500)])
        self.assertGreaterEqual(time.perf_counter(), until)
        self.assertEqual(self.covered, [])

    def test_no_click_into_a_window_that_stays_over_the_game(self):
        h, mouse = self.human(lambda x, y: "Overlay")
        h.move_to(700, 500)
        with mock.patch.object(self.humanize, "COVER_WAIT", 0.2):
            h.click()
        self.assertEqual(mouse.clicks, [])
        self.assertEqual(self.covered, ["Overlay"])

    def test_also_with_the_mouse_pause_turned_off(self):
        self.humanize.CHECK_USER_INPUT = False
        self.addCleanup(setattr, self.humanize, "CHECK_USER_INPUT", True)
        h, mouse = self.human(lambda x, y: "Overlay")
        h.move_to(700, 500)
        with mock.patch.object(self.humanize, "COVER_WAIT", 0.1):
            h.click()
        self.assertEqual(mouse.clicks, [])

    def test_the_window_manager_names_the_covering_window(self):
        import platforms
        from window_manager import WindowManager
        wm = WindowManager()
        wm.selected_window = types.SimpleNamespace(_hWnd=100)
        native = types.SimpleNamespace(window_at=lambda x, y: 100 if x < 500 else 200,
                                       window_title=lambda h: "Discord" if h == 200 else "Metin2")
        with mock.patch.object(platforms, "native", native), \
                mock.patch.object(platforms, "window_handle", lambda w: w._hWnd):
            self.assertIsNone(wm.covering_window(100, 100))
            self.assertEqual(wm.covering_window(700, 100), "Discord")
        with mock.patch.object(platforms, "native", types.SimpleNamespace()), \
                mock.patch.object(platforms, "window_handle", lambda w: w._hWnd):
            self.assertIsNone(wm.covering_window(700, 100))      # no way to tell: clicked as before
