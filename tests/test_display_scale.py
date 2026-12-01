"""A game window enlarged by the display scaling (Windows draws a game that
does not handle 125 / 150 / 200 % scaling larger, smoothed): the bot reads the
scale from the inventory grid's slot pitch (40 px at 125 %), looks at the
inventory at 1:1 and clicks at the enlarged places."""

import os
import unittest

import cv2

from _stubs import install, InventoryScreen, ROOT

install()

import inventory_layout  # noqa: E402
from test_fishing_bot import make_inventory_bot  # noqa: E402
from test_real_client import RING, calibrate, image, window_bot  # noqa: E402

SCALES = (1.25, 1.5, 2.0)


class ScaledInventoryScreen(InventoryScreen):
    """InventoryScreen as it shows on a display scaled by ``scale``."""

    def __init__(self, scale, **kw):
        super().__init__(**kw)
        self.scale = scale
        self.W, self.H = int(round(InventoryScreen.W * scale)), int(round(InventoryScreen.H * scale))

    def config(self):
        return {f"inv_page_{p}_pos": [int(round(x * self.scale)), int(round(y * self.scale))]
                for p, (x, y) in self.TABS.items()}

    def screen_slot_center(self, slot):
        x, y = self.slot_center(slot)
        return (x * self.scale, y * self.scale)

    def render(self):
        frame = super().render()
        return cv2.resize(frame, (self.W, self.H), interpolation=cv2.INTER_LINEAR)

    def click(self, pos, button="left"):
        super().click((pos[0] / self.scale, pos[1] / self.scale), button)


def item(name):
    return cv2.imread(os.path.join(ROOT, "assets", "fishing", name))


class DisplayScaleTests(unittest.TestCase):
    def test_the_scale_is_read_from_the_grid(self):
        for scale in SCALES:
            with self.subTest(scale=scale):
                bot, _m, _l = make_inventory_bot(ScaledInventoryScreen(scale))
                bot._inventory_rect()
                self.assertEqual(bot._inv_rect_source, "grid")
                self.assertAlmostEqual(bot._ui_scale(), scale)

    def test_empty_slots_and_items_are_read(self):
        names = ["Carp_living.jpg", "Shiri_living.jpg", "Gold_item.jpg", "Zander_dead.png"]
        for scale in SCALES:
            with self.subTest(scale=scale):
                screen = ScaledInventoryScreen(scale)
                for slot, name in zip((0, 6, 12, 23), names):
                    screen.pages[0][slot] = item(name)
                bot, _m, _l = make_inventory_bot(screen)
                strip = bot.capture_inventory_area()
                self.assertEqual(len(bot._scan_empty_slots(strip)), 45 - len(names))
                for slot, name in zip((0, 6, 12, 23), names):
                    cx, cy = screen.slot_center(slot)               # 1:1, like the strip
                    ox, oy = bot._inventory_origin()
                    sx, sy = (cx * scale - ox) / scale, (cy * scale - oy) / scale
                    roi = (int(sx) - 22, int(sy) - 22, int(sx) + 22, int(sy) + 22)
                    match = bot.identify_item_in_inventory(strip, roi=roi)
                    self.assertIsNotNone(match, name)
                    self.assertEqual(match[0], name)

    def test_clicks_land_on_the_enlarged_slot(self):
        for scale in SCALES:
            with self.subTest(scale=scale):
                screen = ScaledInventoryScreen(scale)
                screen.pages[0][7] = item("Carp_living.jpg")
                bot, mouse, _l = make_inventory_bot(screen)
                match = bot.identify_item_in_inventory(bot.capture_inventory_area())
                self.assertIsNotNone(match)
                name, (inv_x, inv_y) = match
                bot._handle_item(name, inv_x, inv_y, "open")
                (cx, cy), button = mouse.clicks[0]
                want = screen.screen_slot_center(7)
                self.assertEqual(button, "right")
                self.assertLessEqual(max(abs(cx - want[0]), abs(cy - want[1])), 3 * scale)

    def test_unscaled_window_is_unchanged(self):
        screen = InventoryScreen()
        bot, _m, _l = make_inventory_bot(screen)
        self.assertEqual(bot._ui_scale(), 1.0)
        x, y, w, h = bot._inventory_rect()
        self.assertEqual(bot.capture_inventory_area().shape[:2], (h, w))


class MinigameScaleTests(unittest.TestCase):
    """The minigame panel of a real client (tests/fixtures/real_client,
    window_0231) enlarged: found by its colors at any size; the stock click
    circle (67 px on a 1:1 game) grows with the scale read from the grid."""

    def test_circle_follows_the_scale(self):
        base = image("window_0231.png")
        for scale in SCALES:
            with self.subTest(scale=scale):
                frame = cv2.resize(base, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
                bot = window_bot(frame)
                # the inventory grid was found with slots of 32 x scale px
                bot._grid_locator.grid = inventory_layout.GridFind(0, 0, 32 * scale, 9, 10.0, 1.0)
                self.assertTrue(calibrate(bot, frame))
                cx, cy = bot._circle_center
                self.assertLessEqual(abs(cx - RING["center_from_top_left"][0] * scale), 2 * scale)
                self.assertLessEqual(abs(cy - RING["center_from_top_left"][1] * scale), 2 * scale)
                radius = bot._circle_radius_sq ** 0.5
                self.assertTrue((RING["radius"] - 1) * scale <= radius <= (RING["radius"] + 5) * scale, radius)


if __name__ == "__main__":
    unittest.main()


class JigsawScaleTests(unittest.TestCase):
    """Real Fish Puzzle windows (tests/fixtures/jigsaw_grid) enlarged: with
    the scale read from the inventory, the window is found and its grid and
    crate slots land where the enlarged game draws them."""

    def test_puzzle_window_found_at_the_scale(self):
        from jigsaw_detector import JigsawDetector
        from test_puzzle_locator import GRID_DIR, REAL
        for name in ("client1_empty_board.png", "client2_full_board.png", "puzzle_empty.png"):
            base = cv2.imread(os.path.join(GRID_DIR, name))
            plain = JigsawDetector({}).locate_puzzle(base)
            self.assertIsNotNone(plain, name)
            for scale in SCALES:
                with self.subTest(name=name, scale=scale):
                    frame = cv2.resize(base, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
                    self.assertIsNone(JigsawDetector({}).locate_puzzle(frame))      # 1:1 picture: not found
                    detector = JigsawDetector({})
                    detector.ui_scale = scale
                    loc = detector.locate_puzzle(frame)
                    self.assertIsNotNone(loc)
                    gx, gy = REAL[name]
                    self.assertLessEqual(abs(loc.grid[0] - gx * scale), 2 * scale)
                    self.assertLessEqual(abs(loc.grid[1] - gy * scale), 2 * scale)
                    self.assertLessEqual(abs(loc.grid[2] - 192 * scale), 2)
                    for key, (sx, sy) in plain.slots.items():
                        lx, ly = loc.slots[key]
                        self.assertLessEqual(max(abs(lx - sx * scale), abs(ly - sy * scale)), 2 * scale)
