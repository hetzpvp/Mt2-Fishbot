"""End-to-end jigsaw runs against a simulated event window.

Several simulated game windows sit side by side on one desktop and share a
single cursor and a single focus, exactly like real clients do. Each window
has its own board, crate slots, inventory, dialogs and a piece that follows
the cursor. The bots run on their own threads through the real input lock.

What the simulation checks is that a bot stays in step with its game: it never
opens a crate while a piece is still on the cursor, never tries a placement
the board cannot take, never clicks into another window, and recovers from
the things that go wrong in practice (lost clicks, a dialog that shows up
late)."""

import os
import random
import sys
import threading
import time
import unittest

import cv2
import numpy as np

from _stubs import install, ROOT

install()

import jigsaw_bot as jigsaw_module  # noqa: E402
import dialog_watch  # noqa: E402
from jigsaw_bot import JigsawBot, FULL_BOARD_MASK  # noqa: E402
from jigsaw_solver.jigsaw import FIGURES, Jigsaw, SKIP_ACTION  # noqa: E402

TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)
from minigame_sim.jigsaw_game import (  # noqa: E402
    JigsawGame, figure_cells, W, H, GRID, CELL, CONFIRM, SLOTS, PAGES, INV_ORIGIN)


class Desktop:
    """One cursor, one focused window.

    ``input_frame``: the game reads the mouse once per frame of this many
    seconds, as a real client does. A click then counts only when the cursor
    rested on the target for a frame before the press, the button stayed
    down for a frame, and the cursor was still there a frame after the
    release; anything quicker is lost (``lost_inputs``). 0: every click
    counts at once."""

    def __init__(self, switch_delay=0.0, refuse_focus=0.0, input_frame=0.0):
        self.games = []
        self.pos = (0, 0)
        self.foreground = None
        self.misdirected = 0       # clicks that went to a window that was not in front
        self.lock = threading.Lock()
        self.switch_delay = switch_delay     # seconds a focus switch takes
        self.refuse_focus = refuse_focus     # share of focus requests the OS ignores
        self.refused = 0
        self.rng = random.Random(99)
        self.input_frame = input_frame
        self.moved_at = 0.0
        self.moves = 0             # cursor moves so far (a release is undone by a move within a frame)
        self.down = None           # (time, moves, counted) of the button press
        self.lost_inputs = 0       # clicks a frame-reading game did not see
        self.switches = 0          # focus switches between windows

    def game_at(self, pos):
        for game in self.games:
            if game.left <= pos[0] < game.left + W and game.top <= pos[1] < game.top + H:
                return game
        return None


class SharedMouse:
    name = "sim"

    def __init__(self, desktop):
        self.desktop = desktop

    def move_to(self, x, y):
        d = self.desktop
        with d.lock:
            if (int(x), int(y)) != d.pos:
                d.moved_at = time.perf_counter()
                d.moves += 1
            d.pos = (int(x), int(y))
            game = d.game_at(d.pos)
            if game is not None:
                game.cursor = (d.pos[0] - game.left, d.pos[1] - game.top)

    def position(self):
        return self.desktop.pos

    def _click(self, button):
        d = self.desktop
        with d.lock:
            self._deliver(button)

    def _deliver(self, button):
        d = self.desktop
        game = d.game_at(d.pos)
        if game is None:
            return
        if game is not d.foreground:
            d.misdirected += 1
            return
        game.click(d.pos[0] - game.left, d.pos[1] - game.top, button)

    def click(self, button="left"):
        self.mouse_down(button)
        self.mouse_up(button)

    def mouse_down(self, button="left"):
        d = self.desktop
        if not d.input_frame:
            self._click(button)
            return
        with d.lock:
            now = time.perf_counter()
            d.down = (now, d.moves, now - d.moved_at >= d.input_frame)

    def mouse_up(self, button="left"):
        d = self.desktop
        if not d.input_frame:
            return
        with d.lock:
            if d.down is None:
                return
            down_at, moves, hovered = d.down
            d.down = None
            held = time.perf_counter() - down_at >= d.input_frame
            if not (hovered and held and d.moves == moves):
                d.lost_inputs += 1
                return

        def deliver():
            with d.lock:
                if d.moves != moves:     # left the target before the game read the release
                    d.lost_inputs += 1
                    return
                self._deliver(button)

        threading.Timer(d.input_frame, deliver).start()


class SimWM:
    def __init__(self, desktop, game):
        self.desktop = desktop
        self.game = game
        self.selected_window = object()
        self.last_switch_time = 0.0

    def is_window_available(self):
        return True

    def is_foreground(self):
        return self.desktop.foreground is self.game

    def activate_window(self, force_activate=False):
        d = self.desktop
        if d.foreground is not self.game:
            if d.refuse_focus and d.rng.random() < d.refuse_focus:
                d.refused += 1
                return False
            if d.switch_delay:
                time.sleep(d.switch_delay)
            if d.foreground is not None:
                d.switches += 1
            d.foreground = self.game
            self.last_switch_time = time.perf_counter()
        return True

    def get_window_rect(self):
        return (self.game.left, self.game.top, W, H)

    def invalidate_rect_cache(self):
        pass


class GreedySolver:
    """Stand-in for the DP solver (whose tables take minutes to build):
    first legal placement, otherwise skip."""

    class _Score:
        def __init__(self, action, board):
            self.action, self.next_board = action, board
            self.expected_rounds, self.is_skip = 0.0, action == SKIP_ACTION

    def solve(self, state):
        legal = [a for a in state.legal_actions() if a != SKIP_ACTION]
        return legal[0] if legal else SKIP_ACTION

    def rank_actions(self, board, figure, limit=None, include_skip=True):
        return [self._Score(self.solve(Jigsaw(board, figure, 0)), board)]

    def rank_custom_actions(self, board, mask, max_offset, limit=None):
        out = []
        for action in range(24):
            x, y = Jigsaw.action_to_offsets(action)
            if x <= max_offset[0] and y <= max_offset[1] and not (board & (mask >> action)):
                out.append(self._Score(action, board | (mask >> action)))
        return out[:limit] if limit else out


CONFIG = {
    "confirm_button_pos": CONFIRM,
    "jigsaw_grid_bounds": list(GRID),
    "inv_page_1_pos": PAGES[1],
    "inv_page_2_pos": PAGES[2],
    "capture_backend": "screen",
    "timing_cursor_settle": 0.0,
    "jigsaw_action_delay": 0.01,
    "jigsaw_piece_detection_retry_delay": 0.03,
    "jigsaw_post_crate_piece_wait": 0.03,
    "jigsaw_crate_confirm_delay": 0.0,
    "jigsaw_inventory_page_delay": 0.02,
    "jigsaw_post_complete_wait": 0.1,
    "jigsaw_place_verify_timeout": 0.4,
    "jigsaw_dialog_wait_timeout": 0.5,
    "jigsaw_completion_poll_interval": 0.02,
    # Clicks as fast as they go: the simulated game takes every click at
    # once (see Desktop.input_frame for one that reads the mouse per frame).
    "jigsaw_cursor_glide": 0.0,
    "jigsaw_click_hover": 0.0,
    "jigsaw_click_hover_switch": 0.0,
    "jigsaw_click_hold_careful": 0.0,
    "jigsaw_click_hold": 0.0,
    "jigsaw_click_release": 0.0,
}


class Rig:
    """A desktop with one bot per simulated window."""

    def __init__(self, games, config=None, **desktop_options):
        jigsaw_module.get_solver = lambda: GreedySolver()
        JigsawBot.reset_learned_settings()    # each test is a new run
        self.desktop = Desktop(**desktop_options)
        self.games = games
        self.bots = []
        self.logs = []
        self.pauses = []
        mouse = SharedMouse(self.desktop)
        for i, game in enumerate(games):
            self.desktop.games.append(game)
            wm = SimWM(self.desktop, game)
            bot = JigsawBot(wm, dict(CONFIG, **(config or {})), bot_id=i,
                            on_status_update=self.logs.append,
                            on_pause_change=lambda bid, paused: self.pauses.append((bid, paused)))
            bot.mouse_backend = mouse
            bot.human.mouse = mouse
            bot.capture.grab = game.grab
            bot._SWITCH_SETTLE = 0.0
            bot._PARK_SETTLE = 0.0
            self.bots.append(bot)
        self.threads = []

    def run(self, until, timeout=60.0):
        self.threads = [threading.Thread(target=b.start, daemon=True) for b in self.bots]
        for t in self.threads:
            t.start()
        deadline = time.time() + timeout
        while time.time() < deadline and not until():
            if not any(t.is_alive() for t in self.threads):
                break
            time.sleep(0.02)
        ok = until()
        self.stop()
        return ok

    def stop(self):
        for bot in self.bots:
            bot.stop()
        for t in self.threads:
            t.join(timeout=10)
        assert not any(t.is_alive() for t in self.threads), "a jigsaw worker did not stop"


class JigsawSimTests(unittest.TestCase):
    def assert_in_step(self, rig):
        self.assertEqual(rig.desktop.misdirected, 0, "clicks landed in a window that was not in front")
        for game, bot in zip(rig.games, rig.bots):
            self.assertEqual(game.errors, [], rig.logs[-12:])
            if game.dialog is None and game.held is None:
                seen = bot.detector.detect_grid(game.render())
                self.assertEqual(seen.board_mask, game.mask(), "the bot's reading of the board is wrong")

    def test_single_window_plays_cleanly(self):
        game = JigsawGame()
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.opened >= 14), rig.logs[-12:])
        self.assert_in_step(rig)
        self.assertGreaterEqual(game.placed, 5)
        self.assertEqual(game.page_clicks, 0, "inventory was searched although the slot was full")
        self.assertEqual(game.early_confirms, 0)

    def test_three_windows_in_parallel(self):
        games = [JigsawGame(left=i * W, seed=10 + i) for i in range(3)]
        rig = Rig(games)
        self.assertTrue(rig.run(lambda: all(g.opened >= 10 for g in games), timeout=90), rig.logs[-12:])
        self.assert_in_step(rig)
        for game in games:
            self.assertGreaterEqual(game.placed, 4)
            self.assertEqual(game.page_clicks, 0)

    def test_lost_placement_clicks_do_not_desync(self):
        game = JigsawGame(seed=3, lose_clicks=0.4)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.opened >= 12), rig.logs[-12:])
        self.assertGreater(game.lost, 0)
        self.assert_in_step(rig)
        self.assertTrue(any("clicking again" in m for m in rig.logs))

    def test_lost_clicks_with_three_windows(self):
        games = [JigsawGame(left=i * W, seed=20 + i, lose_clicks=0.3) for i in range(3)]
        rig = Rig(games)
        self.assertTrue(rig.run(lambda: all(g.opened >= 8 for g in games), timeout=120), rig.logs[-12:])
        self.assert_in_step(rig)

    def test_late_dialog_is_waited_for(self):
        game = JigsawGame(seed=5, dialog_delay=0.15)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.opened >= 8), rig.logs[-12:])
        self.assertEqual(game.early_confirms, 0, "confirm was clicked before the dialog existed")
        self.assert_in_step(rig)

    def test_dialog_slower_than_the_wait_is_recovered(self):
        game = JigsawGame(seed=6, dialog_delay=0.3)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.1})
        self.assertTrue(rig.run(lambda: game.placed >= 4, timeout=90), rig.logs[-12:])
        # A dialog later than the wait is waited for a little longer rather
        # than confirmed blindly (a confirm with no dialog hits the world).
        self.assertEqual(game.early_confirms, 0)
        self.assert_in_step(rig)

    def test_board_completion(self):
        game = JigsawGame(pieces=[0] * 40)             # single cells only
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4),
                        rig.logs[-12:])
        self.assert_in_step(rig)
        self.assertEqual(rig.bots[0].boards_completed, game.completed)

    def test_empty_slot_is_refilled_from_the_inventory_once(self):
        game = JigsawGame(normal=0, inventory={2: ("normal", (60, 120), 6)})
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: not rig.threads[0].is_alive(), timeout=90), rig.logs[-12:])
        self.assertEqual(game.opened, 6)               # used the whole stack, then stopped
        self.assertTrue(any("No jigsaw crates left" in m for m in rig.logs), rig.logs[-12:])
        # Two searches of the two pages: the refill, and the one that found nothing.
        self.assertLessEqual(game.page_clicks, 4)
        self.assert_in_step(rig)

    def test_missing_special_crate_is_not_searched_for_every_round(self):
        game = JigsawGame(special=0)
        rig = Rig([game], {"jigsaw_crate_priority": "special_first"})
        self.assertTrue(rig.run(lambda: game.opened >= 10), rig.logs[-12:])
        self.assertLessEqual(game.page_clicks, 2)      # one search, not one per round
        self.assert_in_step(rig)

    def test_special_crate_gives_the_3x2_piece_and_it_is_placed(self):
        game = JigsawGame(special=3)
        rig = Rig([game], {"jigsaw_crate_priority": "special_first"})
        self.assertTrue(rig.run(lambda: game.opened_by["special"] == 3 and game.opened >= 6), rig.logs[-12:])
        self.assert_in_step(rig)
        self.assertEqual(game.special_opened_on[0], 0)
        self.assertEqual(game.special_placed, 3)       # three 3x2 pieces fit an empty board

    def test_special_crate_is_kept_for_boards_where_it_pays(self):
        class Solver(GreedySolver):
            # Worth it on an empty board only: 3 rounds saved there, none elsewhere
            def avg_distance(self, board):
                return 10.0 if board == 0 else 6.0 if bin(board).count("1") == 6 else 5.0

            def rank_custom_actions(self, board, mask, max_offset, limit=None):
                out = super().rank_custom_actions(board, mask, max_offset, limit)
                for score in out:
                    score.expected_rounds = 1.0 + self.avg_distance(score.next_board)
                return out

        game = JigsawGame(special=5, pieces=[0] * 200)      # normal crates give single cells
        rig = Rig([game], {"jigsaw_crate_priority": "special_when_better"})
        jigsaw_module.get_solver = lambda: Solver()
        self.assertTrue(rig.run(lambda: game.completed >= 2 and game.dialog is None and game.placed >= 22,
                                timeout=120), rig.logs[-12:])
        self.assert_in_step(rig)
        self.assertGreaterEqual(len(game.special_opened_on), 2)
        self.assertEqual(set(game.special_opened_on), {0}, "a special crate was spent where it does not pay")
        self.assertGreater(game.opened_by["normal"], game.opened_by["special"])

    def test_last_special_crates_are_used_when_normal_ones_ran_out(self):
        game = JigsawGame(normal=2, special=2, pieces=[0] * 10)
        rig = Rig([game], {"jigsaw_crate_priority": "special_when_better", "jigsaw_special_min_gain": 99})
        self.assertTrue(rig.run(lambda: not rig.threads[0].is_alive(), timeout=90), rig.logs[-12:])
        self.assertEqual(game.opened_by, {"normal": 2, "special": 2})
        self.assert_in_step(rig)

    def test_crates_run_out_and_are_restocked_from_several_pages(self):
        game = JigsawGame(normal=2, special=0, inventory={
            1: [("normal", (60, 80), 3)],
            2: [("special", (100, 120), 1), ("normal", (60, 160), 2)],
        })
        rig = Rig([game], {"jigsaw_crate_priority": "special_first"})
        self.assertTrue(rig.run(lambda: not rig.threads[0].is_alive(), timeout=120), rig.logs[-12:])
        self.assertEqual(game.opened_by, {"normal": 7, "special": 1}, rig.logs[-12:])
        self.assertEqual(game.refills, 3)
        self.assertEqual(game.inventory, {1: [], 2: []})
        self.assertTrue(any("No jigsaw crates left" in m for m in rig.logs), rig.logs[-12:])
        self.assert_in_step(rig)

    def test_pauses_when_no_piece_ever_appears(self):
        game = JigsawGame(gives_pieces=False)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: rig.bots[0].paused, timeout=30), rig.logs[-12:])
        self.assertIn((0, True), rig.pauses)
        self.assertLessEqual(game.opened, 3)
        self.assertEqual(game.errors, [])

    def test_dry_run_touches_nothing(self):
        game = JigsawGame()
        rig = Rig([game], {"jigsaw_dry_run": True})
        rig.run(lambda: False, timeout=1.0)
        self.assertEqual((game.opened, game.placed, rig.desktop.pos), (0, 0, (0, 0)))


class JigsawHardTests(unittest.TestCase):
    """The same game with more going wrong at once."""

    assert_in_step = JigsawSimTests.assert_in_step

    def test_window_anywhere_on_the_desktop(self):
        game = JigsawGame(left=730, top=410, seed=7)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.opened >= 10), rig.logs[-12:])
        self.assert_in_step(rig)
        self.assertGreaterEqual(game.placed, 4)

    def test_five_windows_with_everything_unreliable(self):
        """Two rows of windows, slow focus switches, dialogs and pieces that
        take a different time to appear every round, lost placement clicks."""
        games = [JigsawGame(left=(i % 3) * W, top=(i // 3) * H, seed=50 + i, lose_clicks=0.2,
                            dialog_delay=(0.0, 0.2), piece_delay=(0.0, 0.08)) for i in range(5)]
        rig = Rig(games, switch_delay=0.01)
        self.assertTrue(rig.run(lambda: all(g.opened >= 6 for g in games), timeout=240), rig.logs[-12:])
        self.assert_in_step(rig)
        for game in games:
            self.assertEqual(game.early_confirms, 0, "confirm was clicked before its dialog existed")
            self.assertGreaterEqual(game.placed, 2)

    def test_os_that_sometimes_refuses_to_switch_windows(self):
        games = [JigsawGame(left=i * W, seed=60 + i) for i in range(3)]
        rig = Rig(games, switch_delay=0.005, refuse_focus=0.3)
        self.assertTrue(rig.run(lambda: all(g.opened >= 6 for g in games), timeout=240), rig.logs[-12:])
        self.assertGreater(rig.desktop.refused, 5)
        self.assert_in_step(rig)            # includes: no click reached a window that was not in front

    def test_lost_confirm_clicks(self):
        game = JigsawGame(seed=8, lose_confirms=0.3)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 6, timeout=120), rig.logs[-12:])
        self.assertGreater(game.lost_confirms, 0)
        self.assert_in_step(rig)

    def test_crate_that_does_not_arrive_in_its_slot_is_put_there_again(self):
        game = JigsawGame(normal=0, inventory={2: ("normal", (60, 120), 4)}, lose_slot_clicks=1)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: not rig.threads[0].is_alive(), timeout=90), rig.logs[-12:])
        self.assertEqual(game.lost_slot_clicks, 1)
        self.assertEqual(game.opened, 4, rig.logs[-12:])       # the stack was not lost on the cursor
        self.assertIsNone(game.carrying)
        self.assertTrue(any("did not arrive" in m for m in rig.logs), rig.logs[-12:])
        self.assert_in_step(rig)

    def test_discard_that_is_confirmed_too_early_is_noticed(self):
        # Only 2x2 squares on a board that has no room for one: every piece is discarded
        game = JigsawGame(seed=9, dialog_delay=0.25, pieces=[4] * 50)
        game.board = {(c, r) for c in range(6) for r in range(4) if (c + r) % 2 == 0}
        game.cell_figure = {cell: 0 for cell in game.board}
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.1})
        self.assertTrue(rig.run(lambda: game.discarded >= 3, timeout=120), rig.logs[-12:])
        self.assert_in_step(rig)
        # The confirm waits for the late dialog instead of going out early.
        self.assertEqual(game.early_confirms, 0, rig.logs[-12:])

    def test_stop_in_the_middle_of_a_round_sends_nothing_more(self):
        games = [JigsawGame(left=i * W, seed=70 + i, dialog_delay=(0.0, 0.1)) for i in range(3)]
        rig = Rig(games)
        clicks, stopped_at = [], []
        mouse = rig.bots[0].mouse_backend            # the one mouse all bots share
        click = mouse._click
        mouse._click = lambda button: (clicks.append(time.perf_counter()), click(button))
        for bot in rig.bots:
            stop = bot.stop
            bot.stop = lambda stop=stop: (stopped_at.append(time.perf_counter()), stop())
        rig.run(lambda: all(g.opened >= 4 for g in games), timeout=120)
        # A click that was already on its way out may still land; nothing after that
        late = [round(t - max(stopped_at), 3) for t in clicks if t > max(stopped_at) + 0.05]
        self.assertEqual(late, [])
        self.assert_in_step(rig)


class JigsawRealClientInputTests(unittest.TestCase):
    """What went wrong on a real client (diag 20261122_002413): a game that
    reads the mouse once per frame lost the bot's instant clicks, a discard
    answered late by the server was confirmed a second time with no dialog
    up (which asks to discard again), and a dialog left open blocked every
    crate click after it."""

    assert_in_step = JigsawSimTests.assert_in_step
    # Bot click timing for a 20 ms game frame (the defaults are 60 ms for real frames)
    PACED = {"jigsaw_cursor_glide": 0.02, "jigsaw_click_hover": 0.03,
             "jigsaw_click_hold": 0.03, "jigsaw_click_release": 0.03}

    def test_instant_clicks_are_lost_on_a_game_that_reads_the_mouse_per_frame(self):
        # What the sim's frame model is for: the old clicks get nothing done.
        game = JigsawGame(seed=31)
        rig = Rig([game], input_frame=0.02)
        rig.run(lambda: False, timeout=2.0)
        self.assertEqual(game.opened, 0)
        self.assertGreater(rig.desktop.lost_inputs, 0)

    def test_paced_clicks_play_on_a_game_that_reads_the_mouse_per_frame(self):
        game = JigsawGame(seed=32)
        rig = Rig([game], self.PACED, input_frame=0.02)
        self.assertTrue(rig.run(lambda: game.opened >= 6 and game.placed >= 3, timeout=60), rig.logs[-12:])
        self.assertEqual(rig.desktop.lost_inputs, 0, rig.logs[-12:])
        self.assertEqual(game.stray_discard_dialogs, 0)
        self.assert_in_step(rig)

    def test_two_windows_on_a_game_that_reads_the_mouse_per_frame(self):
        games = [JigsawGame(left=i * W, seed=33 + i) for i in range(2)]
        rig = Rig(games, self.PACED, input_frame=0.02, switch_delay=0.005)
        self.assertTrue(rig.run(lambda: all(g.opened >= 4 for g in games), timeout=90), rig.logs[-12:])
        self.assertEqual(rig.desktop.lost_inputs, 0, rig.logs[-12:])
        self.assert_in_step(rig)

    def test_discard_answered_late_by_the_server_is_not_confirmed_twice(self):
        # Only 2x2 squares on a board that has no room for one: every piece is discarded
        game = JigsawGame(seed=34, pieces=[4] * 50, discard_delay=0.3)
        game.board = {(c, r) for c in range(6) for r in range(4) if (c + r) % 2 == 0}
        game.cell_figure = {cell: 0 for cell in game.board}
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.discarded >= 4, timeout=60), rig.logs[-12:])
        self.assertEqual(game.stray_discard_dialogs, 0, "a confirm went out with no dialog up")
        self.assert_in_step(rig)

    def test_discard_answered_after_the_wait_is_looked_at_again(self):
        # The piece stays on the cursor longer than the bot waits for it to
        # go: no blind second confirm; the next round sees the piece and
        # discards it again the normal way.
        game = JigsawGame(seed=35, pieces=[4] * 50, discard_delay=1.5)
        game.board = {(c, r) for c in range(6) for r in range(4) if (c + r) % 2 == 0}
        game.cell_figure = {cell: 0 for cell in game.board}
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.discarded >= 2, timeout=60), rig.logs[-12:])
        self.assertEqual(game.stray_discard_dialogs, 0, "a confirm went out with no dialog up")
        self.assertEqual(game.errors, [])

    def test_piece_later_than_the_look_is_played_not_discarded(self):
        # Rig run 20261201_000114: the game drew the piece after the bot had
        # stopped looking, with something colored (not a piece) under the
        # cursor meanwhile. The bot discarded a piece it would have known a
        # moment later. Each piece here comes well after the first look.
        game = JigsawGame(seed=36, piece_delay=0.5, stray_color=True)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 3, timeout=60), rig.logs[-12:])
        self.assertEqual(game.discarded, 0, rig.logs[-12:])
        self.assertFalse(any("unknown piece" in m for m in rig.logs), rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_every_piece_drawn_late_is_waited_for(self):
        # A slow client or a laggy line: every piece shows 1.5 s after the
        # crate's Yes. The bot stopped looking after 0.4 s (1 s with colors
        # at the cursor): with nothing seen it opened the next crate while
        # the piece was still coming (the real client ignores that click, so
        # crates "did not open" until a pause, chaos replay P); with colors
        # it discarded the piece as unknown.
        for stray in (False, True):
            with self.subTest(stray_color=stray):
                game = JigsawGame(seed=36, piece_delay=1.5, stray_color=stray)
                rig = Rig([game])
                self.assertTrue(rig.run(lambda: game.placed >= 4, timeout=60), rig.logs[-12:])
                self.assertEqual(game.errors, [], rig.logs[-12:])
                self.assertEqual(game.discarded, 0, rig.logs[-12:])
                self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])

    def test_placement_dialog_is_answered(self):
        # diag 20261122_005427: the server asks "Place the piece here?" after
        # every click on the board; unanswered, no piece ever landed.
        game = JigsawGame(seed=37, place_dialog=True)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 6, timeout=60), rig.logs[-12:])
        self.assertIs(rig.bots[0]._place_dialog, True)
        self.assertEqual(game.stray_discard_dialogs, 0)
        self.assertFalse(any("clicking again" in m for m in rig.logs), rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assert_in_step(rig)

    def test_late_placement_dialog_is_answered_not_clicked_through(self):
        game = JigsawGame(seed=38, place_dialog=True, dialog_delay=(0.0, 0.3))
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.1})
        self.assertTrue(rig.run(lambda: game.placed >= 5, timeout=90), rig.logs[-12:])
        self.assertEqual(game.errors, [])
        self.assertEqual(game.early_confirms, 0)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])

    def test_placement_dialog_on_a_game_that_reads_the_mouse_per_frame(self):
        game = JigsawGame(seed=39, place_dialog=True)
        rig = Rig([game], self.PACED, input_frame=0.02)
        self.assertTrue(rig.run(lambda: game.placed >= 4, timeout=60), rig.logs[-12:])
        self.assertEqual(rig.desktop.lost_inputs, 0, rig.logs[-12:])
        self.assert_in_step(rig)

    def test_server_without_placement_dialog_is_not_waited_on(self):
        game = JigsawGame(seed=40)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 4, timeout=60), rig.logs[-12:])
        self.assertIs(rig.bots[0]._place_dialog, False)
        self.assert_in_step(rig)

    def test_dialog_left_open_is_confirmed_before_the_next_crate(self):
        # A crate dialog that came after the bot had given up on it stays
        # open; the crate clicks after it do nothing unless it is noticed.
        game = JigsawGame(seed=36)
        rig = Rig([game])
        click = game.click

        def click_and_leave_a_dialog(x, y, button):
            placed = game.placed
            click(x, y, button)
            if game.placed != placed and game.placed in (2, 4):
                game.opening, game.dialog, game.dialog_at = "normal", "open", time.perf_counter()

        game.click = click_and_leave_a_dialog
        self.assertTrue(rig.run(lambda: game.placed >= 6, timeout=90), rig.logs[-12:])
        self.assertGreaterEqual(sum("still open; confirming it first" in m for m in rig.logs), 2, rig.logs[-12:])
        self.assertEqual(game.errors, [])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])


class SlowDialogTests(unittest.TestCase):
    """Chaos run 2026-12-04: "Open this box?" drawn 0.5-1.4 s after the
    click (a slow client). The bot gave up at 1 s and the next crate click
    closed the late dialog and asked again (the real client does), late
    again; the dialog going away then looked like one coming, and its Yes
    went onto nothing. 0 crates in 5 minutes."""

    def test_two_refusals_answered_late_do_not_stop_the_bot(self):
        """Guard. Chaos run 2026-12-05 (dialogs up to 1.5 s late, the
        server's answers handled up to 1.2 s late, 10 % of placements
        refused): the bot paused after refusals in a row on such a client.
        Not reproduced here (two refusals answered late are survived); the
        rig's server log of that run was lost."""
        game = JigsawGame(seed=51, place_dialog=True, dialog_delay=(0.6, 0.9),
                          refuse_places=2, answer_delay=1.2)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.3, "jigsaw_late_dialog_wait": 2.0})
        rig.run(lambda: game.placed >= 4 or any(p for _, p in rig.pauses), timeout=90)
        self.assertEqual(game.server_refusals, 2)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertGreaterEqual(game.placed, 4, rig.logs[-12:])

    def test_late_dialogs_left_open_are_not_taken_for_invites(self):
        """Chaos run 2026-12-05: a "Place the piece here?" that came after
        its wait was left open while only the crate's text was known; read
        as someone else's, the bot paused after 30 s."""
        game = JigsawGame(seed=50, dialog_delay=(0.5, 1.4), reask=True, dialog_text=True, place_dialog=True)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.3, "jigsaw_late_dialog_wait": 0.5,
                           "jigsaw_foreign_dialog_wait": 5})
        self.assertTrue(rig.run(lambda: game.placed >= 6, timeout=150), rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_a_crate_dialog_later_than_the_wait_is_not_clicked_away(self):
        """Release tests 2026-12-06 (the test above under load): the crate's
        dialog came after the bot's wait, and the next round's crate click
        asked again from the start, three rounds in a row, and the bot
        paused. Every dialog here comes after the wait."""
        game = JigsawGame(seed=52, reask=True, dialog_text=True)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.3, "jigsaw_late_dialog_wait": 0.5})
        # dialogs on time at first (their text is learned), then the client turns slow
        slow_from = []

        def until():
            if not slow_from and game.placed >= 2:
                game.dialog_delay = (1.0, 1.3)
                slow_from.append(game.placed)
            return bool(slow_from) and game.placed >= slow_from[0] + 4 or any(p for _, p in rig.pauses)
        self.assertTrue(rig.run(until, timeout=120), rig.logs[-12:])
        placed = slow_from[0]
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertGreaterEqual(game.placed, placed + 4, rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_a_scene_that_moved_behind_confirm_is_not_a_dialog(self):
        """Real-client release tests 2026-12-06: the view changed during a
        round (camera zoomed, the character in another place), the area
        behind the Confirm button stayed a dialog's worth from its clear
        look, and the bot waited 30 s for "a dialog that is not the
        jigsaw's", clicked Yes on the world twice and paused."""
        game = JigsawGame(seed=53, dialog_text=True, scene_change_after=2)
        rig = Rig([game], {"jigsaw_foreign_dialog_wait": 6.0})

        def until():
            return game.placed >= 7 or any(p for _, p in rig.pauses)
        self.assertTrue(rig.run(until, timeout=60), rig.logs[-12:])
        self.assertTrue(game.scene_changed)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertGreaterEqual(game.placed, 7, rig.logs[-12:])
        self.assertEqual(game.world_clicks, 0, rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_the_character_changing_behind_confirm_is_not_a_dialog(self):
        """Real-client release tests 2026-12-06, twice: the character behind
        the Confirm point came out of its fishing pose (only ~15 % of the
        window changed), the area stayed 40 from its clear look, and the bot
        took it for a dialog: Yes on the world, a 30 s wait, a pause."""
        game = JigsawGame(seed=54, dialog_text=True, scene_change_after=2,
                          scene_change_area=(CONFIRM[0] - 70, CONFIRM[1] - 90, 160, 170))
        rig = Rig([game], {"jigsaw_foreign_dialog_wait": 6.0})

        def until():
            return game.placed >= 7 or any(p for _, p in rig.pauses)
        self.assertTrue(rig.run(until, timeout=60), rig.logs[-12:])
        self.assertTrue(game.scene_changed)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertGreaterEqual(game.placed, 7, rig.logs[-12:])
        self.assertEqual(game.world_clicks, 0, rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_waiting_for_the_one_shape_that_fits_is_not_a_misread_board(self):
        """Real-client release tests 2026-12-06: two single cells left that
        only one shape closes; the solver skipped every other shape 12 times
        in a row and the bot paused, as if the board were misread. Here the
        solver skips 16 pieces in a row on a board with 6 cells left."""
        mask = 0b111111110101000011111111
        game = JigsawGame(seed=55, pieces=[1, 2, 4, 5] * 10)
        game.board = {(a >> 2, a & 3) for a in range(24) if mask & ((1 << 23) >> a)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {})
        skips = []

        class WaitingSolver(GreedySolver):
            def solve(self, state):
                if len(skips) < 16:
                    skips.append(1)
                    return SKIP_ACTION
                return super().solve(state)
        jigsaw_module.get_solver = lambda: WaitingSolver()

        def until():
            return game.placed >= 1 or any(p for _, p in rig.pauses)
        self.assertTrue(rig.run(until, timeout=120), rig.logs[-12:])
        self.assertEqual(len(skips), 16)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertGreaterEqual(game.placed, 1, rig.logs[-12:])

    def test_pieces_that_fit_nowhere_still_pause(self):
        # a board read with 12 single cells empty (a misread): no shape but
        # the single cell fits anywhere, and none comes
        mask = 0
        for c in range(6):
            for r in range(4):
                if (c + r) % 2:
                    mask |= (1 << 23) >> (c * 4 + r)
        game = JigsawGame(seed=56, pieces=[1, 2, 4, 5] * 6)
        game.board = {(a >> 2, a & 3) for a in range(24) if mask & ((1 << 23) >> a)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_max_consecutive_discards": 6})
        self.assertTrue(rig.run(lambda: any(p for _, p in rig.pauses), timeout=120), rig.logs[-12:])
        self.assertTrue(any("in a row were discarded" in m for m in rig.logs), rig.logs[-12:])

    def _last_piece_late(self, last_dialog):
        """A board one piece short of full on a slow-dialog client:
        ``last_dialog(game)`` gives the last piece's dialog delay (and may
        slow the game's answer to its Yes). Played until the board's result
        was confirmed and counted."""
        # the result OK beside the Confirm button and the dialog clear of the
        # board, as on the rig client
        game = JigsawGame(pieces=[0] * 10, dialog_text=True, place_dialog=True, result_delay=0.3,
                          result_button=(440, 400), clears_at_result=True)
        empty = {(5, 1), (5, 2), (5, 3), (0, 1), (0, 2), (0, 3)}
        for c in range(6):
            for r in range(4):
                if (c, r) not in empty:
                    game.board.add((c, r))
                    game.cell_figure[(c, r)] = (c + r) % 6
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.3, "jigsaw_late_dialog_wait": 0.5,
                           "jigsaw_foreign_dialog_wait": 4, "jigsaw_completion_animation_wait": 0.5,
                           "jigsaw_result_confirm_timeout": 3})
        bot = rig.bots[0]
        delay = game._delay

        def late_last(span):
            return last_dialog(game) if game.dialog == "place" and len(game.board) == 23 else delay(span)
        game._delay = late_last

        def done():
            return game.completed >= 1 and game.dialog is None and bot.boards_completed >= 1
        self.assertTrue(rig.run(done, timeout=60), rig.logs[-14:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertFalse(any("not the jigsaw's is open" in m for m in rig.logs), rig.logs[-12:])
        self.assertEqual(bot.boards_completed, 1)
        self.assertEqual(game.errors, [])

    def test_the_result_after_a_left_open_last_place_dialog(self):
        """Chaos round 8 replay (slow-dialog client): the last piece's
        "Place the piece here?" came after its wait and was confirmed as a
        dialog left open; the board was finished by it, and its result was
        taken for someone else's dialog: a pause."""
        self._last_piece_late(lambda game: 5.0)     # after every wait

    def test_the_result_after_a_late_last_placement(self):
        """Chaos round 8 replay, again: the last piece's dialog came late
        and was confirmed within the placement check, but the client drew
        the piece and the result seconds later: the board was taken as not
        finished, and the result for someone else's dialog."""
        def late(game):
            game.place_delay = 3.0      # the piece reaches the board 3 s after its Yes
            return 0.6                  # after the dialog wait, within the placement check
        self._last_piece_late(late)

    def test_the_result_after_a_last_placement_under_lag(self):
        """Chaos replay 5 (lag only): the last piece's dialog came at once,
        but the board showed the piece, and the result, seconds after its
        Yes; the result was taken for someone else's dialog."""
        def lag(game):
            game.place_delay = 3.0
            return 0.0
        self._last_piece_late(lag)

    def test_a_late_piece_that_does_not_finish_ends_the_board_watch(self):
        """After a late place Yes the board is watched for a finish; the
        piece showing up without one ends the watch at once, and the round
        starts over from a fresh read (chaos replay 5: the round went on
        with the board read before the 6 s watch and planned around a
        piece that had landed meanwhile)."""
        game = JigsawGame(seed=64, dialog_text=True, place_dialog=True)
        game.board.update({(0, 0), (1, 0)})
        rig = Rig([game])
        bot = rig.bots[0]
        bot.running = True
        before = game.mask()
        game.board.add((2, 0))                               # the late piece, board not finished
        bot._left_open_place = (time.perf_counter(), before)
        t0 = time.perf_counter()
        self.assertTrue(bot._finished_by_left_open_place())  # round over: read the board again
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertEqual(bot.boards_completed, 0)
        self.assertIsNone(bot._left_open_place)

    def test_late_crate_dialogs_still_open_crates(self):
        game = JigsawGame(seed=47, dialog_delay=(0.5, 1.4), reask=True)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.3})
        self.assertTrue(rig.run(lambda: game.placed + game.discarded >= 6, timeout=120), rig.logs[-12:])
        self.assertEqual(game.errors, [])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])


class ShortReadBoardTests(unittest.TestCase):
    def test_board_finished_by_a_piece_not_expected_to(self):
        """Chaos run 2026-12-04: the board was read with cells missing; the
        piece was the last one, the board then read full (or already
        cleared for the next one). That is a finished board."""
        bot = Rig([JigsawGame()]).bots[0]
        full = (1 << 24) - 1
        before = 0b111111011100111000110011
        for after, finished in ((full, True), (0, True), (before | 0b11001100, False), (None, False)):
            bot._board_after_place = after
            self.assertEqual(bot._board_finished_unexpectedly(before), finished, after)
        bot._board_after_place = 0
        self.assertFalse(bot._board_finished_unexpectedly(0b11))   # a nearly empty board read empty: no


class WrongSuspectCellsTests(unittest.TestCase):
    """Chaos run 2026-12-05: two empty cells taken for filled (a placement
    refused under lag) made the next piece look like the last one. No result
    came; the board was counted then, and again at its real finish: 5
    boards counted for 4 rewards."""

    def test_a_board_counts_once_when_its_finish_is_seen(self):
        game = JigsawGame(pieces=[0] * 10)
        empty = {(5, 3), (5, 2), (5, 1)}
        for c in range(6):
            for r in range(4):
                if (c, r) not in empty:
                    game.board.add((c, r))
                    game.cell_figure[(c, r)] = (c + r) % 6
        rig = Rig([game], {"jigsaw_completion_animation_wait": 0.3, "jigsaw_result_confirm_timeout": 0.5})
        bot = rig.bots[0]
        bit = lambda c, r: (1 << 23) >> (c * 4 + r)
        bot._suspect_mask = bit(5, 2) | bit(5, 1)
        bot._suspect_board = game.mask()
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None, timeout=60), rig.logs[-12:])
        time.sleep(0.5)
        self.assertEqual(bot.boards_completed, 1, rig.logs[-12:])
        self.assertEqual(game.errors, [])


    def test_an_invite_in_the_result_wait_is_not_the_result(self):
        """Chaos round 8 replay: a board taken as finished (a suspect cell
        counted as filled) was not; a guild invite came during its result
        wait, the saved OK point lay between the invite's Yes and No, and
        that click counted a board with no reward."""
        ok = (440, 384)                       # between the invite's Yes and No
        game = JigsawGame(pieces=[0] * 10, dialog_text=True, result_button=ok)
        empty = {(5, 3), (5, 2), (5, 1)}
        for c in range(6):
            for r in range(4):
                if (c, r) not in empty:
                    game.board.add((c, r))
                    game.cell_figure[(c, r)] = (c + r) % 6
        rig = Rig([game], {"jigsaw_completion_animation_wait": 0.3, "jigsaw_result_confirm_timeout": 2.0,
                           "jigsaw_result_button_pos": list(ok)})
        bot = rig.bots[0]
        game.dialog, game.dialog_at = "result", 0.0      # the result as an earlier board showed it
        bot._remember_result_look(ok)
        game.dialog = None
        bit = lambda c, r: (1 << 23) >> (c * 4 + r)
        bot._suspect_mask = bit(5, 2) | bit(5, 1)
        bot._suspect_board = game.mask()
        wait = bot._confirm_board_result

        def invite_then_wait():
            if game.completed == 0:          # the board is not really finished
                game.invite = ("Lyria invites you to a party.", time.perf_counter() + 4.0)
                game.invite_shown = False
            return wait()
        bot._confirm_board_result = invite_then_wait
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None, timeout=60), rig.logs[-12:])
        time.sleep(0.5)
        self.assertEqual(bot.boards_completed, 1, rig.logs[-12:])
        self.assertEqual((game.invites_accepted, game.invite_clicks), (0, 0), rig.logs)


class ResultLeftOpenTests(unittest.TestCase):
    """Chaos run 2026-12-05: a party invite open after a finished board; the
    result OK point lay between the invite's Yes and No, and the "result
    dialog left open" path clicked there twice (any dialog-sized change at
    the OK point passed, the foreign-dialog guard only covers Confirm)."""

    def _near_full(self, game, empty):
        for c in range(6):
            for r in range(4):
                if (c, r) not in empty:
                    game.board.add((c, r))
                    game.cell_figure[(c, r)] = (c + r) % 6

    def test_an_invite_over_the_result_ok_is_not_clicked(self):
        game = JigsawGame(seed=51, pieces=[0] * 40, dialog_text=True, result_button=(400, 365),
                          invites=(10 ** 6, 10 ** 6, None))
        self._near_full(game, {(5, 3), (5, 2), (5, 1)})
        rig = Rig([game], {"jigsaw_completion_animation_wait": 0.3, "jigsaw_foreign_dialog_wait": 4,
                           "jigsaw_result_button_pos": [400, 365]})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None, timeout=60), rig.logs[-12:])
        game.invite_next = time.perf_counter()     # an invite now, and it stays
        rig.run(lambda: any(p for _, p in rig.pauses), timeout=40)
        self.assertGreaterEqual(game.invites_shown, 1)
        self.assertEqual(game.invite_clicks, 0, rig.logs[-12:])
        self.assertEqual(game.invites_accepted, 0, "the invite was accepted")

    def test_a_result_left_open_is_still_confirmed(self):
        # its OK point known (rig run 20261201_122507); the first OK click
        # and the click again are both lost: the result stays up and is
        # confirmed before the next round, its look matching the one seen
        game = JigsawGame(seed=52, pieces=[0] * 40, dialog_text=True, result_button=(400, 365),
                          lose_result_clicks=2)
        self._near_full(game, {(5, 3), (5, 2), (5, 1)})
        rig = Rig([game], {"jigsaw_completion_animation_wait": 0.3, "jigsaw_result_button_pos": [400, 365]})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 2,
                                timeout=60), rig.logs[-12:])
        self.assertEqual(game.lost_result_clicks, 2)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertEqual(rig.bots[0].boards_completed, 1, rig.logs[-12:])


class StaleFrameTests(unittest.TestCase):
    """Chaos run 2026-12-05 (slow PC, place dialog): the last piece's click
    was followed by a hitch; one stale frame still showed the held piece over
    the empty cells, the board read full, and the bot saved "this server
    asks nothing" (jigsaw_place_dialog False). The late "Place the piece
    here?" then came up during the result wait; its Yes/No gap lay on the
    saved result OK point: clicked as the result, the board counted with no
    reward, then clicked twice more and a pause."""

    def test_a_late_place_dialog_is_not_taken_for_the_result(self):
        game = JigsawGame(seed=53, pieces=[0] * 40, dialog_text=True, place_dialog=True,
                          result_button=(400, 365))
        for c in range(6):
            for r in range(4):
                if (c, r) not in {(5, 3), (5, 2), (5, 1)}:
                    game.board.add((c, r))
                    game.cell_figure[(c, r)] = (c + r) % 6
        rig = Rig([game], {"jigsaw_completion_animation_wait": 0.3, "jigsaw_result_button_pos": [400, 365],
                           "jigsaw_result_confirm_timeout": 3.0})
        bot = rig.bots[0]
        self.assertTrue(rig.run(lambda: game.placed >= 2, timeout=60), rig.logs[-12:])
        game.hitch, game.dialog_delay = 0.8, 0.9      # the last piece: a stutter, its dialog late
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None, timeout=60), rig.logs[-12:])
        time.sleep(1.0)
        self.assertEqual(bot.boards_completed, 1, rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertIsNot(bot._place_dialog, False, "one stale reading taught 'no place dialog'")


class ForeignDialogTests(unittest.TestCase):
    """Someone else's question dialog (a party or guild invite) where the
    jigsaw's dialogs show, with the same Yes: chaos run 2026-12-04, the
    stale-dialog check confirmed a guild invite (the Yes missed it by a
    pixel row only because that invite was 10 px taller). The bot knows its
    own dialogs by their message line and never says Yes to another one."""

    def test_own_dialogs_with_text_play_cleanly(self):
        game = JigsawGame(seed=41, dialog_text=True, place_dialog=True)
        rig = Rig([game])
        def done():
            # each dialog's text is known once its outcome showed it was the jigsaw's
            return game.placed >= 6 and len(rig.bots[0]._own_texts) == 3
        self.assertTrue(rig.run(done, timeout=90), (sorted(rig.bots[0]._own_texts), rig.logs[-12:]))
        self.assertEqual(game.errors, [])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertEqual(set(rig.bots[0]._own_texts), {"crate", "discard", "place"})

    def test_invites_are_never_accepted(self):
        # an invite every 0.7 s, open for 0.35 s: over crate, discard, place
        # and result dialogs. Half the time covered, the bot may well stop
        # and ask (an invite swallows the discard's right-click); it must
        # never say Yes to one.
        game = JigsawGame(seed=42, dialog_text=True, place_dialog=True, invites=(4.0, 0.7, 0.35))
        rig = Rig([game])
        rig.run(lambda: game.invites_shown >= 25 or any(p for _, p in rig.pauses), timeout=120)
        self.assertGreaterEqual(game.invites_shown, 8, rig.logs[-12:])
        self.assertEqual(game.invites_accepted, 0, "an invite was accepted")
        self.assertGreaterEqual(game.placed + game.discarded, 3, rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_occasional_invites_do_not_stop_the_bot(self):
        # first one once the bot has seen its own dialogs (before that, an
        # invite that comes up in place of the very first crate dialog
        # cannot be told from it: a known limit, ~0.3 s once per kind and run)
        game = JigsawGame(seed=45, dialog_text=True, place_dialog=True, invites=(5.0, 6.0, 1.5))
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 10 and game.invites_shown >= 3, timeout=120),
                        rig.logs[-12:])
        self.assertEqual(game.invites_accepted, 0, "an invite was accepted")
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])

    def test_invite_left_open_after_the_first_round(self):
        # the invite comes once the bot knows its dialogs, and stays:
        # waited for, then the player is asked
        game = JigsawGame(seed=43, dialog_text=True, invites=(4.0, 10 ** 6, None))
        rig = Rig([game], {"jigsaw_foreign_dialog_wait": 1.5})
        self.assertTrue(rig.run(lambda: any(p for _, p in rig.pauses), timeout=60), rig.logs[-12:])
        self.assertEqual(game.invites_accepted, 0, "the invite was accepted")
        self.assertTrue(any("not the jigsaw's" in m for m in rig.logs), rig.logs[-12:])

    def test_invites_one_after_another_while_other_windows_play(self):
        # chaos run 2026-12-05 (4 windows): rounds came 7-14 s apart while
        # the input lock went round the other windows, so invites and
        # notices 2-3 s apart read as one dialog open for 30 s: a pause.
        # Here another "window" holds the lock 3 s at a time (longer than
        # the wait, as 7-14 s were to 30 s), and an invite is open 2 s of
        # every 3: no single one stays up for the 2.5 s wait.
        from utils import input_lock
        game = JigsawGame(seed=47, dialog_text=True, place_dialog=True, invites=(5.0, 3.0, 2.0))
        rig = Rig([game], {"jigsaw_foreign_dialog_wait": 2.5})
        stop = threading.Event()

        def other_window():
            while not stop.is_set():
                with input_lock:
                    stop.wait(3.0)
                stop.wait(0.4)
        hog = threading.Thread(target=other_window, daemon=True)
        hog.start()
        try:
            rig.run(lambda: game.invites_shown >= 9 or any(p for _, p in rig.pauses), timeout=90)
        finally:
            stop.set()
            hog.join(5)
        self.assertEqual(game.invites_accepted, 0, "an invite was accepted")
        self.assertGreaterEqual(game.invites_shown, 9, rig.logs[-12:])
        self.assertFalse(any("not the jigsaw's" in m and "paused" in m for m in rig.logs), rig.logs[-12:])
        # some progress (how much depends on the load: the lock is shared)
        self.assertGreaterEqual(game.placed + game.discarded, 1, rig.logs[-12:])

    def _left_open_rig(self):
        game = JigsawGame(seed=60, dialog_text=True, place_dialog=True)
        rig = Rig([game])
        bot = rig.bots[0]
        game.dialog, game.dialog_at = "open", 0.0          # the crate's text is known
        bot._own_texts["crate"] = [bot._text_mask()]
        game.dialog = None
        game.held, game.held_at = 0, 0.0                    # a piece in hand, drawn at the cursor
        bot._current_cursor_relative = lambda: (620, 140)
        bot._foreign_seen_at = -1e9                         # no invite seen for a long time
        return game, bot

    def test_an_invite_right_after_a_discard_click_is_not_taken_for_it(self):
        # chaos round 8 (2026-12-05): an invite came 1 s after a discard
        # click whose dialog text was not known yet, with no invite in the
        # 30 s before: taken for the discard dialog left open, and accepted
        game, bot = self._left_open_rig()
        game.invite, game.invite_next = ("Lyria invites you to a party.", None), None
        for kind in ("discard", "place", "crate"):
            bot._asked = (kind, time.perf_counter() - 2.0)
            self.assertFalse(bot._own_dialog(None), kind)

    def test_a_notice_over_the_cursor_is_not_discarded_as_a_piece(self):
        # chaos round 8 replay: a notice ("connection is unstable", OK) came
        # over the crate dialog and the cursor; its colors were taken for an
        # unknown piece and discarded, and an invite that came during that
        # discard's dialog wait got the Yes
        game = JigsawGame(seed=62, dialog_text=True, gives_pieces=False, stray_color=True)
        rig = Rig([game])
        bot = rig.bots[0]
        right = []
        click = game.click

        def counting(x, y, button="left", *args, **kwargs):
            if button == "right":
                right.append((x, y))
            return click(x, y, button, *args, **kwargs)
        game.click = counting
        look = bot._look_for_piece

        def look_after_notice(*args, **kwargs):
            bot._foreign_seen_at = time.perf_counter()     # someone else's dialog a moment ago
            return look(*args, **kwargs)
        bot._look_for_piece = look_after_notice
        rig.run(lambda: sum("looking at the hand again" in m for m in rig.logs) >= 2
                or any("discarding" in m.lower() for m in rig.logs), timeout=30)
        self.assertEqual(right, [], rig.logs[-8:])
        self.assertFalse(any("Discarding jigsaw piece" in m for m in rig.logs), rig.logs[-8:])

    def test_the_first_invite_during_a_late_discard_wait_gets_no_yes(self):
        # chaos round 10 (2026-12-06): colors at the cursor after a crate that
        # gave nothing were discarded as an unknown piece, the right-click
        # asked nothing, and the run's first guild invite came 1.4 s later,
        # during the wait for a late discard dialog: it got the Yes (no
        # foreign dialog seen before, the discard text not proven yet)
        game = JigsawGame(seed=63, dialog_text=True, gives_pieces=False, stray_color=True)
        rig = Rig([game])
        bot = rig.bots[0]
        click = game.click
        armed = []

        def invite_after_right_click(x, y, button="left", *args, **kwargs):
            if button == "right" and not armed:
                armed.append(True)
                game.invites = (0.0, 10 ** 6, None)          # one invite, open until answered
                game.invite_next = time.perf_counter() + 0.8
            return click(x, y, button, *args, **kwargs)
        game.click = invite_after_right_click
        rig.run(lambda: game.invites_shown >= 1 and game.invite is None
                or game.invites_accepted or any(p for _, p in rig.pauses), timeout=40)
        self.assertTrue(armed, rig.logs[-8:])
        self.assertEqual(game.invites_shown, 1, rig.logs[-8:])
        self.assertEqual(game.invites_accepted, 0, "the invite got the discard's Yes")

    def test_no_first_discard_yes_for_an_unrecognized_piece_with_invites_around(self):
        game, bot = self._left_open_rig()
        game.invite, game.invite_next = ("Lyria invites you to a party.", None), None
        bot._foreign_seen_at = time.perf_counter() - 10.0     # an invite 10 s ago
        self.assertFalse(bot._discard_dialog_ok(False))     # discarding something not recognized
        self.assertTrue(bot._discard_dialog_ok(True))       # a recognized piece: as before
        bot._foreign_seen_at = -1e9
        self.assertTrue(bot._discard_dialog_ok(False))      # no invites around: as before

    def test_a_late_place_question_left_open_is_the_bots_own(self):
        # the place question hides the held piece: proof it is the game's
        game, bot = self._left_open_rig()
        game.dialog, game.dialog_at, game.pending_place = "place", 0.0, [(0, 0)]
        bot._asked = ("place", time.perf_counter() - 2.0)
        bot._placement_seen = False                         # the click's piece did not show up
        self.assertTrue(bot._own_dialog(None))
        bot._asked = ("discard", time.perf_counter() - 2.0)
        self.assertFalse(bot._own_dialog(None))

    def test_after_a_placement_landed_no_dialog_is_its_place_question(self):
        # the piece is on the board, so none is drawn at the cursor anyway:
        # an invite at the next round start is not a place question left open
        game, bot = self._left_open_rig()
        game.held = None
        game.invite, game.invite_next = ("Lyria invites you to a party.", None), None
        bot._asked = ("place", time.perf_counter() - 2.0)
        bot._placement_seen = True
        self.assertFalse(bot._own_dialog(None))

    def test_the_foreign_wait_ends_when_an_own_dialog_shows_under_it(self):
        # chaos round 8: a crate dialog came up, a guild invite covered it at
        # once (Yes held back), the invite left, the crate dialog stayed:
        # the same Yes button, so the wait went on for 30 s and paused
        game, bot = self._left_open_rig()
        game.held = None
        bot._confirm_clear = bot._confirm_area()           # nothing open yet
        game.dialog, game.dialog_at = "open", 0.0           # the bot's own crate dialog
        bot.config["jigsaw_foreign_dialog_wait"] = 5.0
        bot.running = True
        bot._foreign_since = time.perf_counter()
        t0 = time.perf_counter()
        bot._watch_foreign_dialog()
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertIsNone(bot._foreign_since)

    def test_an_invite_during_the_rest_on_yes_is_not_accepted(self):
        # chaos round 8 replay: the crate dialog's text was checked, then the
        # cursor rested on Yes for 100 ms; an invite came up 6 ms after the
        # check and got the press
        game = JigsawGame(seed=61, dialog_text=True)
        rig = Rig([game])
        bot = rig.bots[0]
        state = {"sent": False}
        rest = bot._hover

        def hover(*args, **kwargs):
            rest(*args, **kwargs)     # the invite comes up at the end of the rest
            if not state["sent"] and game.dialog == "open" and game._dialog_up():
                state["sent"] = True
                game.invite, game.invite_next = ("Lyria invites you to a party.", None), None
        bot._hover = hover
        rig.run(lambda: state["sent"] and game.invite is not None
                and any("not the jigsaw's" in m for m in rig.logs), timeout=20)
        self.assertTrue(state["sent"], rig.logs[-12:])
        self.assertEqual(game.invites_accepted + game.invites_unseen_clicks, 0, "the invite got the Yes")

    def test_unknown_dialog_before_any_own_one_is_left_alone(self):
        # open before the bot has seen a dialog of its own: not known to be one
        game = JigsawGame(seed=44, dialog_text=True, invites=(0.0, 10 ** 6, None))
        rig = Rig([game], {"jigsaw_foreign_dialog_wait": 1.0})
        rig.run(lambda: any(p for _, p in rig.pauses), timeout=30)
        self.assertEqual(game.invites_accepted, 0, "the invite was accepted")


class GameQuestionAfterBoardClickTests(unittest.TestCase):
    """Chaos round 9 (2026-12-06, slow PC): the server refused a placement,
    the piece came back on the cursor, and the bot's next board click came
    out as the game's own "Discard this piece?". That text was not known
    yet (no discard in the run), so it was waited out as someone else's
    dialog: 30 s, then a pause. With the held piece hidden under it, it is
    the game's: answered No, and the piece is played again."""

    def test_the_games_discard_question_after_a_board_click_is_answered_no(self):
        game = JigsawGame(seed=71, pieces=[0] * 60, dialog_text=True, place_dialog=True,
                          hide_on_discard=True, stray_discard_on_board={4})
        rig = Rig([game], {"jigsaw_foreign_dialog_wait": 3.0})
        rig.run(lambda: game.placed >= 6 or any(p for _, p in rig.pauses), timeout=60)
        self.assertEqual(game.stray_discard_dialogs, 1, rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertEqual(game.no_answers, 1, rig.logs[-12:])
        self.assertEqual(game.discarded, 0, "the piece was discarded")
        self.assertGreaterEqual(game.placed, 6, rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_an_invite_after_a_board_click_is_not_answered(self):
        # the piece is still drawn under an invite: not the game's question,
        # nothing clicked on it (waited out as before)
        game = JigsawGame(seed=72, pieces=[0] * 60, dialog_text=True, place_dialog=True)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 2, timeout=60), rig.logs[-12:])
        bot = rig.bots[0]
        game.held, game.held_at = 0, 0.0
        game.invite, game.invite_next = ("Lyria invites you to a party.", None), None
        bot._asked = ("place", time.perf_counter() - 2.0)
        bot._placement_seen = False
        cursor = bot._parked_point() or (620, 140)
        bot._current_cursor_relative = lambda: cursor
        game.cursor = cursor
        self.assertFalse(bot._answer_no_after_board_click())
        self.assertEqual(game.invite_clicks, 0)


class StaleDialogDrawnTests(unittest.TestCase):
    """Chaos run 2026-12-06 (slow PC): an answered dialog stays drawn for a
    while. The place click's "before" picture showed the crate's dialog,
    that picture became the clear Confirm area, every dialog after it
    looked like none, and a late "Discard this piece?" stayed open unseen:
    no crate opened again. Still-drawn dialogs were also taken for dialogs
    left open, and their Yes clicked on the world every round."""

    def test_an_answered_dialog_still_drawn_is_waited_out(self):
        game = JigsawGame(seed=81, pieces=[0] * 80, dialog_text=True, place_dialog=True, stale_dialog=0.5)
        rig = Rig([game])
        bot = rig.bots[0]
        self.assertTrue(rig.run(lambda: game.placed >= 8, timeout=60), rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertFalse(any("left open" in m for m in rig.logs), rig.logs[-12:])
        self.assertEqual(game.world_clicks, 0, "a Yes went to a dialog that was only still drawn")
        time.sleep(0.7)
        clear = dialog_watch.read_patch(game.grab, bot.confirm_button_pos)
        self.assertLess(dialog_watch.difference(bot._confirm_clear, clear), dialog_watch.CHANGED,
                        "a picture of a dialog was kept as the clear Confirm area")
        # a dialog really left open is still seen
        game.held, game.held_at = 0, 0.0
        game.dialog, game.dialog_at = "discard", 0.0
        bot.running = True          # checked directly: a stopped bot decides nothing
        self.assertTrue(bot._stale_dialog_up())
        bot.running = False


class TwoWindowRoundTests(unittest.TestCase):
    """Diag 20261122_093507 (two real clients): a crate click the game did
    not take was followed by a Yes on no dialog (the world behind the button
    moved the watched patch by 15.08, just over the old threshold of 15), the
    character's surroundings got clicked, a right-click "discarded" a piece
    that was never there, and the input lock was held 2.6 s meanwhile. The
    bots also swapped the shared cursor after nearly every step: about 10
    cursor jumps and 5 focus switches per crate where 4-5 and 1 do."""

    def test_lost_crate_click_is_clicked_again_and_the_world_is_never_clicked(self):
        game = JigsawGame(seed=31, lose_crate_clicks=0.3, confirm_flicker=18)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.2})
        self.assertTrue(rig.run(lambda: game.opened >= 10, timeout=60), rig.logs[-12:])
        self.assertGreater(game.lost_crate_clicks, 0)
        self.assertEqual(game.world_clicks, 0, "a Yes went out with no dialog up")
        self.assertEqual(game.early_confirms, 0)
        self.assertEqual(game.stray_discard_dialogs, 0)
        self.assertEqual(rig.pauses, [])
        self.assertTrue(any("clicking it again" in m for m in rig.logs),
                        "a lost crate click was waited out instead of clicked again")
        self.assertFalse(any("Discarding" in m and "unknown" in m for m in rig.logs),
                         "a piece that never came was discarded")

    def test_dialog_left_open_is_known_by_its_look(self):
        # Rig run 20261130_231751: the Yes on "Open this box?" was lost. Against
        # the area's older clear picture the open dialog changed it by only
        # 23.6 (the world behind had shifted; dialog-sized is 25), so it was
        # taken for gone. Once a crate really opened, its dialog's look is known.
        world = 31                                      # the sim's world at the Confirm point
        game = JigsawGame(seed=37, dialog_shade=world + 41)
        bot = Rig([game]).bots[0]
        bot.running = True
        now_clear = bot._confirm_area()
        game.opening, game.dialog, game.dialog_at = "normal", "open", time.perf_counter()
        self.assertTrue(bot._wait_for_dialog(now_clear, 0.0))
        bot._confirm_clear = np.full_like(now_clear, world + 18)   # older picture: the world was lighter
        self.assertFalse(bot._dialog_still_up(), "23 from the old picture: not dialog-sized")
        bot._crate_dialog_as = bot._dialog_seen_as
        bot._learn_yes_look()                           # a piece came: the dialog was real
        self.assertTrue(bot._dialog_still_up(), "the open dialog has the learned look")
        self.assertTrue(bot._stale_dialog_up())
        game.dialog = None                              # closed: the world, 18 from the old picture
        self.assertFalse(bot._dialog_still_up())
        self.assertFalse(bot._stale_dialog_up())

    def test_crates_teach_the_yes_look_and_lost_yes_clicks_still_play(self):
        game = JigsawGame(seed=38, lose_confirms=0.15, confirm_flicker=12)
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 8, timeout=90), rig.logs[-12:])
        bot = rig.bots[0]
        self.assertTrue(dialog_watch.learned(bot.confirm_button_pos, bot._YES_LOOK, owner=bot.bot_id))
        self.assertGreater(game.lost_confirms, 0)
        self.assertEqual(game.world_clicks, 0, "a Yes went out with no dialog up")
        self.assertEqual(game.errors, [])
        self.assertEqual(rig.pauses, [], rig.logs[-12:])

    def test_moving_world_behind_confirm_is_not_a_dialog(self):
        game = JigsawGame(seed=32, gives_pieces=False, confirm_flicker=18)
        game.slots["normal"] = 0          # nothing to open: only the world moves
        game.inventory = {}
        bot = Rig([game]).bots[0]
        bot.running = True                # the waits run only while the bot does
        baseline = bot._confirm_area()
        self.assertFalse(bot._wait_for_dialog(baseline, 0.0))

    def test_crate_that_never_opens_pauses_without_clicking_the_world(self):
        game = JigsawGame(seed=33, lose_crate_clicks=1.0, confirm_flicker=18)
        rig = Rig([game], {"jigsaw_dialog_wait_timeout": 0.2})
        rig.run(lambda: bool(rig.pauses), timeout=30)
        self.assertTrue(rig.pauses, rig.logs[-12:])
        self.assertEqual(game.world_clicks, 0)
        self.assertEqual(game.opened, 0)

    def test_two_windows_take_turns_per_crate(self):
        games = [JigsawGame(left=i * W, seed=40 + i) for i in range(2)]
        rig = Rig(games)
        self.assertTrue(rig.run(lambda: all(g.opened >= 12 for g in games), timeout=90), rig.logs[-12:])
        opened = sum(g.opened for g in games)
        switches = rig.desktop.switches / opened
        moves = rig.desktop.moves / opened
        self.assertLessEqual(switches, 1.3, f"{switches:.2f} focus switches per crate")
        self.assertLessEqual(moves, 6.5, f"{moves:.2f} cursor jumps per crate")
        for game in games:
            self.assertEqual(game.errors, [])
            self.assertEqual(game.world_clicks, 0)


class ResultDialogTests(unittest.TestCase):
    """diag 20261122_082918: the result ("Puzzle complete! You received:
    ...") had its OK in the middle of the window, 52.5 % down; the bot
    waited 3 s and then watched a point 80 px lower for 13 s."""

    def _finish_board(self, **game_options):
        game_options.setdefault("result_delay", 1.2)
        game = JigsawGame(pieces=[0] * 40, **game_options)   # single cells only
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4,
                                timeout=60), rig.logs[-12:])
        return game, rig

    def test_ok_in_the_middle_of_the_window_is_clicked_at_once(self):
        game, rig = self._finish_board(result_button=(W // 2 - 1, int(round(H * 0.525))))
        self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
        self.assertLess(game.result_answered_after[0], 0.6)
        self.assertEqual(rig.bots[0].boards_completed, 1)

    def test_a_button_seen_before_the_result_does_not_leave_the_result_open(self):
        # release tests 2026-12-06: something with a button came up beside
        # the board's result before the result did; the bot clicked it, saw
        # the result still up with its OK elsewhere, and left it open (the
        # next round took it for an invite and paused)
        # the OK 40 px right of Confirm, as on the real client
        game, rig = self._finish_board(decoy_at_result=(560, 470, 1.0), dialog_text=True,
                                       result_button=(CONFIRM[0] + 40, CONFIRM[1] - 6))
        self.assertGreaterEqual(game.decoy_clicks, 1, "the test did not lure the bot")
        self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
        self.assertEqual(rig.bots[0].boards_completed, 1)
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])

    def test_the_world_changing_with_the_result_does_not_hide_it(self):
        # release tests 2026-12-06: the character changed pose as the board's
        # result came; the result and the world made one changed area too
        # large to be a dialog, a patch of the world was clicked as its OK,
        # and the result was left open
        game, rig = self._finish_board(scene_change_after=2, dialog_text=True,
                                       result_button=(CONFIRM[0] + 40, CONFIRM[1] - 6))
        self.assertTrue(game.scene_changed)
        self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
        self.assertEqual(rig.bots[0].boards_completed, 1)
        self.assertEqual(game.world_clicks, 0, rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])

    def test_a_board_cleared_before_it_was_read_full_is_counted(self):
        # release tests 2026-12-06 (test_reference_grip): the last piece
        # finished the board, the game cleared it at once, the bot read an
        # empty board instead of a full one, took the board as unfinished and
        # left its result open (the next round took it for an invite: pause)
        game, rig = self._finish_board(clears_at_result=True, result_delay=0.3, dialog_text=True,
                                       result_button=(440, 400))
        self.assertEqual(rig.bots[0].boards_completed, 1, rig.logs[-12:])
        self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])

    def test_a_result_look_saved_beside_the_shared_ok_point_still_counts(self):
        # release tests 2026-12-06: the windows share the learned OK point
        # (399, 319), one window had clicked and saved the result's look at
        # (399, 321); its open result was then not recognized (a pause)
        game, rig = self._finish_board(dialog_text=True, result_button=(440, 400))
        bot = rig.bots[0]
        game.dialog, game.dialog_at = "result", 0.0
        time.sleep(0.1)
        bot._remember_result_look((440, 402))
        self.assertTrue(bot._looks_like_result((440, 400)))
        self.assertTrue(bot._result_button_at((440, 400)))
        game.dialog = None
        time.sleep(0.1)
        self.assertFalse(bot._looks_like_result((440, 400)))
        self.assertFalse(bot._looks_like_result((470, 400)))   # a look saved elsewhere says nothing

    def test_ok_lower_down_still_works(self):
        game, rig = self._finish_board()
        self.assertLess(game.result_answered_after[0], 0.6)

    def test_dialog_at_the_top_of_the_window_is_found(self):
        # Nothing about the dialog's place is assumed
        game, rig = self._finish_board(result_button=(W // 2 + 150, 60))
        self.assertLess(game.result_answered_after[0], 0.6)
        learned = rig.bots[0]._learned_result_point
        self.assertIsNotNone(learned)
        self.assertLessEqual(abs(learned[0] - (W // 2 + 150)), 4)
        self.assertLessEqual(abs(learned[1] - 60), 4)

    def test_ok_is_searched_once_then_its_saved_place_is_used(self):
        game = JigsawGame(pieces=[0] * 60, result_delay=0.6, result_button=(W // 2 + 150, 60))
        near_full = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.board = set(near_full)
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3})
        bot = rig.bots[0]
        saved, searches = [], []
        bot.on_setting_learned = lambda key, value: saved.append((key, value))
        pick = bot._pick_result_button
        bot._pick_result_button = lambda *a, **k: (searches.append(game.completed), pick(*a, **k))[1]
        click = game.click

        def click_and_refill(x, y, button):
            click(x, y, button)
            if game.completed == 1 and game.dialog is None and not game.board:
                game.board = set(near_full)        # the next board, nearly done as well
                game.cell_figure = {cell: 4 for cell in game.board}

        game.click = click_and_refill
        self.assertTrue(rig.run(lambda: len(game.result_answered_after) >= 2, timeout=60), rig.logs[-12:])
        keys = dict(saved)
        point = keys.get("jigsaw_result_button_pos")
        self.assertIsNotNone(point, saved)
        self.assertLessEqual(abs(point[0] - (W // 2 + 150)), 4)
        self.assertEqual(keys.get("position_window_sizes", {}).get("jigsaw_result_button_pos"), [W, H])
        self.assertTrue(searches and set(searches) == {1}, f"searched during boards {sorted(set(searches))}")
        self.assertLess(game.result_answered_after[1], 0.6)

    def test_saved_ok_point_from_another_window_size_is_searched_again(self):
        game = JigsawGame(pieces=[0] * 40, result_delay=0.5, result_button=(W // 2 + 150, 60))
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3, "jigsaw_result_button_pos": [10, 10],
                           "position_window_sizes": {"jigsaw_result_button_pos": [1024, 768]}})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 2,
                                timeout=60), rig.logs[-12:])
        self.assertLess(game.result_answered_after[0], 0.6)

    def test_placement_dialog_answer_is_saved(self):
        game = JigsawGame(seed=41, place_dialog=True)
        rig = Rig([game])
        saved = []
        rig.bots[0].on_setting_learned = lambda key, value: saved.append((key, value))
        self.assertTrue(rig.run(lambda: game.placed >= 2, timeout=60), rig.logs[-12:])
        self.assertIn(("jigsaw_place_dialog", True), saved)

    def test_saved_no_placement_dialog_recovers_when_the_server_asks(self):
        game = JigsawGame(seed=42, place_dialog=True)
        rig = Rig([game], {"jigsaw_place_dialog": False})
        self.assertTrue(rig.run(lambda: game.placed >= 3, timeout=60), rig.logs[-12:])
        self.assertIs(rig.bots[0]._place_dialog, True)

    def test_set_ok_point_is_used(self):
        game = JigsawGame(pieces=[0] * 40, result_delay=0.5, result_button=(150, 520))
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3, "jigsaw_result_button_pos": [150, 520]})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4,
                                timeout=60), rig.logs[-12:])
        self.assertLess(game.result_answered_after[0], 0.6)

    def test_ok_point_saved_during_the_round_is_watched_not_searched(self):
        # Rig run 20261204_155744 (4 windows): another window saved the OK
        # point after this one had opened its crate, so there was no picture
        # of that spot from before. The whole window was searched instead, a
        # spot beside the dialog clicked, and saved for every window.
        game = JigsawGame(pieces=[0] * 40, result_delay=0.5, result_button=(150, 520))
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3, "jigsaw_result_button_pos": [150, 520]})
        bot = rig.bots[0]
        bot._result_points = lambda: []           # nothing saved yet when the crates were opened
        searched = []
        real_pick = bot._pick_result_button
        bot._pick_result_button = lambda *a, **k: searched.append(1) or real_pick(*a, **k)
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4,
                                timeout=60), rig.logs[-12:])
        self.assertLess(game.result_answered_after[0], 0.6)
        self.assertEqual(searched, [])

    def test_lost_ok_click_on_the_result_dialog_is_clicked_again(self):
        # Rig run 20261201_122507: the OK click at the saved point was not
        # taken; the next round clicked the crate dialog's Confirm point on
        # the result dialog's body twice and paused.
        game = JigsawGame(pieces=[0] * 40, result_delay=0.3, result_button=(150, 520), lose_result_clicks=1)
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3, "jigsaw_result_button_pos": [150, 520]})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4,
                                timeout=30), rig.logs[-12:])
        self.assertEqual(game.lost_result_clicks, 1)
        self.assertEqual(rig.pauses, [], rig.logs[-12:])
        self.assertEqual(game.errors, [])


    def test_a_lost_ok_click_that_leaves_the_button_pressed_is_clicked_again(self):
        # release tests 2026-12-06: after an OK click the game did not take,
        # the second click was refused as "not the result" and the open
        # result led to a pause
        game = JigsawGame(pieces=[0] * 40, result_delay=0.3, result_button=(CONFIRM[0] + 40, CONFIRM[1] - 6),
                          lose_result_clicks=1, pressed_after_lost=True, dialog_text=True)
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4,
                                timeout=60), rig.logs[-12:])
        self.assertEqual(game.lost_result_clicks, 1)
        self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_a_lost_ok_click_on_a_button_lit_under_the_cursor_is_clicked_again(self):
        # release tests 2026-12-06 (test_top_left_grip): the first OK click
        # was lost; for the second the cursor stood on the button, lit by the
        # game, its look 43 from the one saved: "not the result", not
        # clicked. The next round's clear picture of the OK spot was taken
        # with the result still up, so the result was never seen as left
        # open: taken for an invite, a pause.
        game = JigsawGame(pieces=[0] * 40, result_delay=0.3, result_button=(CONFIRM[0] + 40, CONFIRM[1] - 6),
                          lose_result_clicks=1, hover_lit=60, dialog_text=True)
        game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
        game.cell_figure = {cell: 4 for cell in game.board}
        rig = Rig([game], {"jigsaw_post_complete_wait": 0.3})
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 4,
                                timeout=60), rig.logs[-12:])
        self.assertEqual(game.lost_result_clicks, 1)
        self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
        self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
        self.assertEqual(game.errors, [])

    def test_a_result_left_open_into_the_next_round_is_still_seen(self):
        # release tests 2026-12-06: both OK clicks lost, the result open when
        # the next round took its clear picture of the OK spot: the result
        # matched that picture, was not seen as left open, and was taken
        # for an invite (a pause). With the OK point saved, and found on screen
        # (not saved yet: saved once the result is seen gone).
        ok = (CONFIRM[0] + 40, CONFIRM[1] - 6)
        for saved in (True, False):
            with self.subTest(saved=saved):
                game = JigsawGame(pieces=[0] * 40, result_delay=0.3, result_button=ok,
                                  lose_result_clicks=2, hover_lit=60, dialog_text=True)
                game.board = {(c, r) for c in range(6) for r in range(4)} - {(5, 3), (4, 3)}
                game.cell_figure = {cell: 4 for cell in game.board}
                config = {"jigsaw_post_complete_wait": 0.3, "jigsaw_foreign_dialog_wait": 6}
                if saved:
                    config["jigsaw_result_button_pos"] = list(ok)
                rig = Rig([game], config)
                self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None and game.placed >= 6,
                                        timeout=60), rig.logs[-12:])
                self.assertEqual(game.lost_result_clicks, 2)
                self.assertEqual(len(game.result_answered_after), 1, rig.logs[-12:])
                self.assertFalse(any(p for _, p in rig.pauses), rig.logs[-12:])
                self.assertEqual(game.errors, [])

class PlacementPointTests(unittest.TestCase):
    """Where the bot clicks to place a piece. A client takes the cell under
    the cursor, steps back by the cell the piece is gripped at, and pushes
    the piece's box back inside the board. diag 20261122_010555: the red Z
    never fit while the middle of its outline was clicked. Player video
    2026-12-04: on a server that grips the line of 3 by its top row, the
    line aimed at rows 0-2 landed on rows 1-3 ("does not fit"), every time."""

    BOUNDS = (30, 41, 194, 125)          # a real client's grid

    def _points(self):
        from jigsaw_solver.jigsaw import Jigsaw
        game = JigsawGame()
        rig = Rig([game])
        bot = rig.bots[0]
        grid = bot.detector.detect_grid(game.render())
        grid = grid.__class__(True, self.BOUNDS, grid.cell_centers, 0, 1.0)
        for name, spec in bot.pieces.items():
            if spec.figure_index is None:
                continue
            for action in range(24):
                x, y = Jigsaw.action_to_offsets(action)
                if x > spec.max_offset[0] or y > spec.max_offset[1]:
                    continue
                cells = bot._cells_for_action(action, spec)
                yield name, spec, action, cells, bot._target_for_action(grid, action, spec)

    def _landing(self, point, size, grip):
        gx, gy, gw, gh = self.BOUNDS
        cw, ch = gw / 6.0, gh / 4.0
        col, row = (point[0] - gx) / cw, (point[1] - gy) / ch
        # well inside its cell, never on a border the clients split differently
        self.assertGreater(min(col % 1, 1 - col % 1), 0.2, point)
        self.assertGreater(min(row % 1, 1 - row % 1), 0.2, point)
        return (min(max(int(col) - grip[0], 0), 6 - size[0]), min(max(int(row) - grip[1], 0), 4 - size[1]))

    def test_every_placement_lands_on_its_cells_on_a_reference_client(self):
        from minigame_sim.jigsaw_game import REFERENCE_GRIPS
        for name, spec, action, cells, point in self._points():
            size = JigsawBot._size_of(cells)
            want = (min(c % 6 for c in cells), min(c // 6 for c in cells))
            grip = REFERENCE_GRIPS.get(spec.figure_index, (0, 0))
            self.assertEqual(self._landing(point, size, grip), want, (name, action, point))

    def test_placements_against_an_edge_land_right_with_any_grip(self):
        for name, spec, action, cells, point in self._points():
            size = JigsawBot._size_of(cells)
            want = (min(c % 6 for c in cells), min(c // 6 for c in cells))
            for grip_col in range(size[0]):
                for grip_row in range(size[1]):
                    got = self._landing(point, size, (grip_col, grip_row))
                    if want[1] == 0 or want[1] + size[1] == 4:
                        self.assertEqual(got[1], want[1], (name, action, (grip_col, grip_row)))
                    if want[0] == 0 or (want[0] + size[0] == 6 and size[0] < 3):
                        self.assertEqual(got[0], want[0], (name, action, (grip_col, grip_row)))

    def test_line_of_3_always_lands_whatever_the_grip(self):
        for name, spec, action, cells, point in self._points():
            if JigsawBot._size_of(cells) != (1, 3):
                continue
            want = (cells[0] % 6, min(c // 6 for c in cells))
            for grip_row in range(3):
                self.assertEqual(self._landing(point, (1, 3), (0, grip_row)), want, (action, grip_row))


class ServerGripTests(unittest.TestCase):
    """Servers that grip pieces by their top-left cell (player video 2026-12-04)."""

    FULL = {(c, r) for c in range(6) for r in range(4)}

    def _run(self, game):
        game.cell_figure = {cell: 0 for cell in game.board}
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None, timeout=60),
                        rig.logs[-15:])
        return rig

    def test_line_of_3_in_the_top_rows(self):
        from minigame_sim.jigsaw_game import TOP_LEFT_GRIPS
        for grips in (None, TOP_LEFT_GRIPS):
            with self.subTest(grips=grips):
                game = JigsawGame(pieces=[1] + [0] * 10, grips=grips)
                game.board = self.FULL - {(4, 0), (4, 1), (4, 2)}     # the video's board
                self._run(game)
                self.assertEqual(game.refused, [])
                self.assertEqual(game.discarded, 0)

    def test_line_of_3_in_the_bottom_rows(self):
        from minigame_sim.jigsaw_game import TOP_LEFT_GRIPS
        for grips in (None, TOP_LEFT_GRIPS):
            with self.subTest(grips=grips):
                game = JigsawGame(pieces=[1] + [0] * 10, grips=grips)
                game.board = self.FULL - {(2, 1), (2, 2), (2, 3)}
                self._run(game)
                self.assertEqual(game.refused, [])
                self.assertEqual(game.discarded, 0)

    def test_z_in_a_middle_column_is_placed_with_the_other_grip(self):
        from minigame_sim.jigsaw_game import TOP_LEFT_GRIPS
        game = JigsawGame(pieces=[5] + [0] * 10, grips=TOP_LEFT_GRIPS)
        game.board = self.FULL - {(1, 0), (2, 0), (2, 1), (3, 1), (5, 3)}   # not the last piece
        rig = self._run(game)
        self.assertEqual(len(game.refused), 2)          # the click and its lost-click retry, gripped by the middle
        self.assertEqual(game.discarded, 0)
        self.assertEqual(rig.bots[0]._landing_correction.get((3, 2)), (1, 0))

    def test_z_on_a_reference_client_needs_no_second_try(self):
        game = JigsawGame(pieces=[5] + [0] * 10)
        game.board = self.FULL - {(1, 0), (2, 0), (2, 1), (3, 1), (5, 3)}   # not the last piece
        rig = self._run(game)
        self.assertEqual(game.refused, [])
        self.assertEqual(rig.bots[0]._landing_correction, {})
        self.assertIn((3, 2), rig.bots[0]._grip_proven)


class SavedAimCorrectionTests(unittest.TestCase):
    """Aim corrections saved in the settings, then played on a server that
    grips pieces as saved, or the other way (a player who moved servers)."""

    FULL = ServerGripTests.FULL

    def _run(self, game, saved):
        game.cell_figure = {cell: 0 for cell in game.board}
        rig = Rig([game], config={"jigsaw_landing_correction": saved})
        learned = []
        rig.bots[0].on_setting_learned = lambda key, value: (
            learned.append((key, value)) if key == "jigsaw_landing_correction" else None)
        self.assertTrue(rig.run(lambda: game.completed >= 1 and game.dialog is None, timeout=60),
                        rig.logs[-15:])
        return rig, learned

    def test_a_saved_z_correction_needs_no_second_try(self):
        from minigame_sim.jigsaw_game import TOP_LEFT_GRIPS
        game = JigsawGame(pieces=[5] + [0] * 10, grips=TOP_LEFT_GRIPS)
        game.board = self.FULL - {(1, 0), (2, 0), (2, 1), (3, 1), (5, 3)}
        rig, learned = self._run(game, {"3x2": [1, 0]})
        self.assertEqual(game.refused, [])
        self.assertEqual(game.discarded, 0)
        self.assertEqual(learned, [])

    def test_a_z_correction_saved_on_another_server_is_dropped(self):
        game = JigsawGame(pieces=[5] + [0] * 10)          # this server grips the Z by its middle
        game.board = self.FULL - {(1, 0), (2, 0), (2, 1), (3, 1), (5, 3)}
        rig, learned = self._run(game, {"3x2": [1, 0]})
        self.assertEqual(game.discarded, 0)
        self.assertEqual(rig.bots[0]._landing_correction, {})
        self.assertEqual(learned, [("jigsaw_landing_correction", {})])

    def test_a_square_correction_saved_on_another_server_is_dropped(self):
        # Not a 3-wide piece: no grip retry; the plain aim is tried instead
        # of discarding the piece and marking empty cells as filled.
        game = JigsawGame(pieces=[4] + [0] * 10)
        game.board = self.FULL - {(2, 1), (3, 1), (2, 2), (3, 2), (5, 3)}
        rig, learned = self._run(game, {"2x2": [1, 0]})
        self.assertGreaterEqual(len(game.refused), 1)
        self.assertEqual(game.discarded, 0)
        self.assertEqual(rig.bots[0]._landing_correction, {})
        self.assertEqual(learned, [("jigsaw_landing_correction", {})])

    def test_a_correction_learned_in_a_window_is_used_by_the_others(self):
        from minigame_sim.jigsaw_game import TOP_LEFT_GRIPS
        games = [JigsawGame(left=i * W, pieces=[5] + [0] * 10, grips=TOP_LEFT_GRIPS) for i in range(2)]
        for game in games:
            game.board = self.FULL - {(1, 0), (2, 0), (2, 1), (3, 1), (5, 3)}
            game.cell_figure = {cell: 0 for cell in game.board}
        rig = Rig(games)
        first = threading.Thread(target=rig.bots[0].start, daemon=True)
        rig.threads = [first]
        first.start()
        deadline = time.time() + 30
        while time.time() < deadline and not rig.bots[0]._landing_correction:
            time.sleep(0.02)
        self.assertEqual(rig.bots[0]._landing_correction, {(3, 2): (1, 0)}, rig.logs[-15:])
        second = threading.Thread(target=rig.bots[1].start, daemon=True)   # started once the first learned
        rig.threads.append(second)
        second.start()
        deadline = time.time() + 60
        while time.time() < deadline and not all(g.completed >= 1 and g.dialog is None for g in games):
            time.sleep(0.02)
        done = all(g.completed >= 1 for g in games)
        rig.stop()
        self.assertTrue(done, rig.logs[-15:])
        self.assertEqual(len(games[0].refused), 2)
        self.assertEqual(games[1].refused, [])            # aimed right the first time
        self.assertEqual(sum(g.discarded for g in games), 0)


class CrateSlotLayoutTests(unittest.TestCase):
    """The crate slots of a real puzzle window, where the bot clicks them."""

    def test_slot_points_are_the_slot_centers_of_a_real_client(self):
        from jigsaw_detector import JigsawDetector, JigsawGridResult
        frame = cv2.imread(os.path.join(ROOT, "tests", "fixtures", "jigsaw_grid", "puzzle_empty.png"))
        grid = JigsawGridResult(True, (16, 35, 192, 128), [], 0, 1.0)
        det = JigsawDetector({})
        centers = det._crate_slot_centers(grid)
        # Slot frames measured in the fixture: centered at (245.5, 77.5) and (245.5, 128.5)
        for section, (mx, my) in {"special": (245.5, 77.5), "normal": (245.5, 128.5)}.items():
            x, y = centers[section]
            self.assertLessEqual(abs(x - mx), 1.5, section)
            self.assertLessEqual(abs(y - my), 1.5, section)
        slots = det.detect_crate_slots(frame, grid)
        self.assertEqual(slots.available, {"normal"})     # a crate with 4 in it
        self.assertEqual(slots.missing, {"special"})      # the empty golden frame

    def test_sim_slots_follow_the_detector_layout(self):
        from jigsaw_detector import JigsawDetector, JigsawGridResult
        centers = JigsawDetector({})._crate_slot_centers(JigsawGridResult(True, GRID, [], 0, 1.0))
        self.assertEqual(centers, SLOTS)


class SolverSingletonTests(unittest.TestCase):
    def test_concurrent_starts_build_one_solver(self):
        import jigsaw_solver.deterministic as det
        built = []

        class Slow:
            def __init__(self):
                built.append(1)

            def run(self):
                time.sleep(0.05)

        old_cls, old_cached = det.Deterministic, det._cached_solver
        det.Deterministic, det._cached_solver = Slow, None
        try:
            got = []
            threads = [threading.Thread(target=lambda: got.append(det.get_solver())) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(built), 1)
            self.assertEqual(len({id(s) for s in got}), 1)
        finally:
            det.Deterministic, det._cached_solver = old_cls, old_cached


if __name__ == "__main__":
    unittest.main()


class JigsawInventoryFullTests(unittest.TestCase):
    """Every inventory page full: the board's reward would be lost, so the
    solver pauses before opening a crate instead of playing."""

    def test_full_inventory_pauses_before_a_board(self):
        game = JigsawGame(seed=3, full_pages={1, 2, 3, 4})
        rig = Rig([game])
        rig.run(lambda: any("every inventory page is full" in m for m in rig.logs), timeout=20)
        self.assertTrue(any("every inventory page is full" in m for m in rig.logs), rig.logs[-8:])
        self.assertEqual(game.opened, 0)

    def test_room_on_a_later_page_plays(self):
        game = JigsawGame(seed=3, full_pages={1})
        rig = Rig([game])
        self.assertTrue(rig.run(lambda: game.placed >= 3, timeout=60), rig.logs[-12:])
