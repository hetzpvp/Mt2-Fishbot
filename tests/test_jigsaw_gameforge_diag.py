"""Diag 20261213_151033 (GameForge DE server, two 800x600 clients, bot
2.1.1): "it does not find the accept button".

W1: the crate's dialog ("Willst du das verwenden?") came up while the cursor
was still on the crate, whose tooltip lay over the dialog's message line.
That line, read then, was what the dialog had to keep reading like until
its Yes; with the cursor on Ja the tooltip was gone, the line read 0.53
apart, the Yes was refused as "someone else's dialog", and the dialog was
waited out for good.

W2: the first search for the puzzle window ran on a render that came out
black but for the title bar (mean 12.5); the defined grid lay 10 px off this
client's puzzle window, the next search was due only 2 s later, and the bot
paused after 4 misses in 1.5 s."""

import os
import sys
import unittest

import numpy as np

from _stubs import install, ROOT

install()

from screen_capture import frame_usable, window_frame_usable  # noqa: E402

TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)
from minigame_sim.jigsaw_game import JigsawGame, W, H  # noqa: E402

import test_jigsaw_sim as jsim  # noqa: E402


class CrateTooltipOverTheDialogTests(unittest.TestCase):
    def test_crate_dialog_under_the_crates_tooltip_gets_its_yes(self):
        game = JigsawGame(seed=91, dialog_text=True, crate_tooltip=True)
        rig = jsim.Rig([game])
        self.assertTrue(rig.run(lambda: game.opened >= 5, timeout=30), rig.logs[-12:])
        self.assertEqual(game.errors, [], rig.logs[-12:])
        self.assertEqual(rig.pauses, [])
        self.assertFalse(any("not the jigsaw's" in m for m in rig.logs), rig.logs[-12:])

    def test_invites_are_still_refused_with_the_tooltip(self):
        game = JigsawGame(seed=92, dialog_text=True, place_dialog=True, crate_tooltip=True,
                          invites=(3.0, 0.7, 0.35))
        rig = jsim.Rig([game])
        rig.run(lambda: game.invites_shown >= 10 or any(p for _, p in rig.pauses), timeout=60)
        self.assertGreaterEqual(game.invites_shown, 5, rig.logs[-12:])
        self.assertEqual(game.invites_accepted, 0, "an invite was accepted")
        self.assertGreaterEqual(game.opened, 3, rig.logs[-12:])


def _black_but_title(h=H, w=W):
    frame = np.zeros((h, w, 3), np.uint8)
    frame[:30] = 255          # the window's white title bar over a black game
    return frame


class BlackRenderAndOffGridTests(unittest.TestCase):
    def test_puzzle_found_after_a_black_first_render_with_an_off_grid(self):
        game = JigsawGame(seed=93, puzzle_at=(30, 30))
        gx, gy, gw, gh = game.grid
        rig = jsim.Rig([game], {"jigsaw_grid_bounds": [gx + 10, gy + 10, gw, gh]})
        bot = rig.bots[0]
        black = {"left": 1}

        def grab(x, y, w, h):
            if (x, y, w, h) == (0, 0, W, H) and black["left"] > 0:
                black["left"] -= 1
                return _black_but_title()
            return game.grab(x, y, w, h)

        bot.capture.grab = grab
        self.assertTrue(rig.run(lambda: game.opened >= 4, timeout=30), rig.logs[-12:])
        self.assertEqual(black["left"], 0)
        self.assertEqual(rig.pauses, [], rig.logs[-12:])
        self.assertEqual(bot.detector.puzzle.grid, game.grid)
        self.assertEqual(game.errors, [], rig.logs[-12:])

    def test_black_render_with_title_bar_is_no_window_picture(self):
        frame = _black_but_title(639, 816)
        self.assertTrue(frame_usable(frame))           # the generic check passes it
        self.assertFalse(window_frame_usable(frame))
        rng = np.random.default_rng(1)
        dark_scene = rng.integers(0, 40, size=(639, 816, 3), dtype=np.uint8)
        dark_scene[560:] = 120                         # the interface at the bottom
        self.assertTrue(window_frame_usable(dark_scene))
        self.assertTrue(window_frame_usable(JigsawGame(seed=1).render()))
        self.assertFalse(window_frame_usable(np.zeros((639, 816, 3), np.uint8)))


if __name__ == "__main__":
    unittest.main()
