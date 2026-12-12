"""Drops on a GameForge server with two clients (diag 20261212_224409,
bot 2.1.0): fish set to drop stayed in the bag and one window stopped
after three failed drops. Four causes, each replayed in the simulator:

1. A new item is drawn with a glow until the cursor passes over its slot.
   The slot was read with the glow before the right-click that opens or
   kills a living fish; the glow going as the cursor arrived was taken for
   the game's answer. The pickup came before the real answer (the fish
   killed, 0.6-0.8 s after the click), which took the item off the cursor:
   no drop dialog, "drop failed".
2. A killed fish joins a stack of its dead kind elsewhere on the page.
   Its slot was empty, the bot took it for opened, and the dead fish
   stayed in the bag.
3. About 1 capture in 20 came back black. One black read after the
   Confirm click made a dropped fish "still in its slot".
4. Getting on or off the horse (quick skip) fades the character in and
   out where the dialogs open: taken for someone else's dialog, the drop
   was given up.

Nothing here touches the desktop."""

import os
import sys
import unittest

from _stubs import install, ROOT

install()

TOOLS = os.path.join(ROOT, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from minigame_sim import bench  # noqa: E402


def game_and_config(**kw):
    """The player's setup: no Drop / Sell step, the ground click asks yes /
    no at once; everything caught is dropped."""
    opts = dict(direct_yes_no=True)
    opts.update(kw)
    game = bench.quick_game("official", **opts)
    cfg = {f"inv_page_{i + 1}_pos": list(t) for i, t in enumerate(game.tabs)}
    actions = {n: "drop" for n in game._items}
    cfg.update({"auto_fish_handling": True, "fish_actions": actions, "drop_button_pos": None,
                "confirm_button_pos": list(game.confirm_button)})
    return game, cfg


def failures(logs):
    return [m for m in logs if "could not be picked up" in m or "Drop of" in m and "stopped" in m
            or "still in its slot after the drop" in m or "drops in a row failed" in m]


def left_on_page(game, *names):
    with game.lock:
        return {slot: name for slot, name in game.pages[0].items() if name in names}


class GameForgeDropTests(unittest.TestCase):

    def test_late_kill_of_a_glowing_fish_is_dropped(self):
        # Cause 1: the kill answers 0.7 s after the right-click
        game, cfg = game_and_config(new_item_glow=True, kill_chance=1.0, answer_delay=0.7,
                                    catch_names=["Salmon_living.jpg"])
        bot, logs = bench.run(game, cfg, games=5, timeout=120)
        self.assertGreaterEqual(game.stats["killed"], 3, logs[-12:])
        self.assertGreaterEqual(game.stats["dropped"], 3, logs[-12:])
        self.assertEqual(failures(logs), [])
        self.assertNotEqual(bot.stop_reason, "drop_failing")
        self.assertIsNone(game.carrying, "item left on the cursor")
        # (the last catch may still be in hand when the run ends)
        self.assertLessEqual(len(left_on_page(game, "Salmon_living.jpg", "Salmon_dead.png")), 1)

    def test_glow_alone_is_not_the_answer(self):
        # The kill answers quickly but the glow is there: the drop takes the
        # dead fish, never the living one the answer took back
        game, cfg = game_and_config(new_item_glow=True, kill_chance=1.0, answer_delay=0.35,
                                    catch_names=["Mandarinfish_living.jpg"])
        bot, logs = bench.run(game, cfg, games=4, timeout=120)
        self.assertGreaterEqual(game.stats["dropped"], 2, logs[-12:])
        self.assertEqual(failures(logs), [])
        self.assertEqual(game.stats["drop_cancelled"], 0, logs[-12:])

    def test_dead_fish_that_joined_a_stack_is_dropped(self):
        # Cause 2: the first drop is refused (a ground click the game
        # ignores), so a dead Salmon stays; the next kill joins its stack
        game, cfg = game_and_config(new_item_glow=True, kill_chance=1.0, answer_delay=0.3,
                                    blocked_ground_clicks=1, catch_names=["Salmon_living.jpg"])
        bot, logs = bench.run(game, cfg, games=5, timeout=120)
        self.assertGreaterEqual(game.stats["killed_onto_stack"], 1, logs[-12:])
        # Every Salmon caught went: nothing but the catch in hand remains
        self.assertLessEqual(len(left_on_page(game, "Salmon_dead.png")), 1, logs[-12:])
        with game.lock:
            stacked = [k for k, n in game.stacks.items() if game.pages[k[0]].get(k[1]) == "Salmon_dead.png"]
        self.assertEqual(stacked, [], "a stack of dead Salmon stayed in the bag")

    def test_black_captures_do_not_fail_a_drop(self):
        # Cause 3: one capture in six comes back black
        game, cfg = game_and_config(blank_chance=0.17, catch_names=["Bleach_item.jpg"])
        bot, logs = bench.run(game, cfg, games=7, timeout=150)
        self.assertGreaterEqual(game.stats["dropped"], 4, logs[-12:])
        self.assertFalse([m for m in logs if "still in its slot after the drop" in m], logs[-12:])
        self.assertNotEqual(bot.stop_reason, "drop_failing")

    def test_world_fading_where_the_dialogs_open(self):
        # Cause 4: every pickup sets the character fading in or out there
        game, cfg = game_and_config(button_fade_on_pickup=99, catch_names=["Bleach_item.jpg"])
        bot, logs = bench.run(game, cfg, games=5, timeout=120)
        self.assertGreaterEqual(game.stats["dropped"], 3, logs[-12:])
        self.assertFalse([m for m in logs if "already open where the drop dialog shows" in m], logs[-12:])
        self.assertEqual(failures(logs), [])

    def test_someone_elses_dialog_still_stops_the_drop(self):
        # The still dialog the cover check is for (chaos round 12) is
        # still told apart from the fading world
        game, cfg = game_and_config(invite_on_pickup=1, catch_names=["Bleach_item.jpg"])
        bot, logs = bench.run(game, cfg, games=4, timeout=120)
        self.assertEqual(game.invites_accepted, 0, logs[-12:])
        self.assertGreaterEqual(game.stats["dropped"], 2, logs[-12:])


if __name__ == "__main__":
    unittest.main()
