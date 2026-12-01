"""The inventory grid found in the picture (inventory_layout.find_grid /
GridLocator) instead of assumed right below the lowest page tab.

Servers lay the page buttons out differently (4 in a row, two rows of two,
below the grid, split above and below); the 5 x 9 grid of 32 px slots is the
same everywhere. Fixtures (tests/fixtures/inventory_grid): the right half
(x >= 400) of real 800x600 windows of the test rig's client, stock layout
(two tabs above the grid, at y 231): a page with a few stacks, a full page,
and a closed inventory. The other layouts are made from them by moving the
real tab bar; display scaling (125-200 %) by enlarging the whole window."""

import os
import unittest

import cv2
import numpy as np

from _stubs import install, ROOT

install()

import inventory_layout as il  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "inventory_grid")
GRID = (632, 244)                 # the grid's corner in the window (uiscript: 624 + 8, -2 + 246)
TABS = {1: (673, 231), 2: (750, 231)}
BAR = (634, 222, 156, 19)         # the two-tab bar: x, y, w, h


def window(name):
    """The 800x600 window with the fixture in its right half."""
    part = cv2.imread(os.path.join(FIXTURES, name))
    assert part is not None, name
    win = np.full((600, 800, 3), 60, np.uint8)
    win[:, 400:] = part
    return win


def locate(win, tabs, **config):
    h, w = win.shape[:2]
    cfg = {f"inv_page_{p}_pos": list(v) for p, v in tabs.items()}
    cfg.update(config)
    locator = il.GridLocator()
    rect, source = locator.strip(cfg, w, h, lambda x, y, ww, hh: win[y:y + hh, x:x + ww])
    return locator.grid, rect, source


def layouts(win):
    """{name: (window, tabs, grid corner)} with the real tab bar moved."""
    x, y, w, h = BAR
    bar = win[y:y + h, x:x + w].copy()
    tab = bar[:, :w // 2]
    four = np.hstack([cv2.resize(tab, (w // 4, h))] * 4)[:, :w]
    row = lambda yy, n: {i + 1: (x + w // (2 * n) + i * (w // n), yy + h // 2) for i in range(n)}  # noqa: E731
    gy = GRID[1]
    out = {}
    a = win.copy()
    a[y:y + h, x:x + w] = four
    out["4 in a row above"] = (a, row(y, 4), GRID)
    b = win.copy()
    b[24:y - h, x - 10:x + w + 10] = win[24 + h:y, x - 10:x + w + 10]     # equipment up a bar's height
    b[y - h:y, x:x + w] = bar
    out["two rows of two above"] = (b, {**row(y - h, 2), **{k + 2: v for k, v in row(y, 2).items()}}, GRID)
    c = win.copy()
    c[y:y + 290, x - 4:x + w + 4] = win[gy:gy + 290, x - 4:x + w + 4]      # grid up, bar under it
    c[y + 290:y + 290 + h, x:x + w] = bar
    out["2 below"] = (c, row(y + 290, 2), (GRID[0], y))
    d = c.copy()
    d[y + 290:y + 290 + h, x:x + w] = four
    out["4 in a row below"] = (d, row(y + 290, 4), (GRID[0], y))
    e = win.copy()
    e[gy + 290:gy + 290 + h, x:x + w] = bar
    out["2 above, 2 below"] = (e, {**TABS, 3: (TABS[1][0], gy + 290 + h // 2), 4: (TABS[2][0], gy + 290 + h // 2)},
                               GRID)
    return out


class GridFinderTests(unittest.TestCase):
    def assertGrid(self, grid, corner, scale=1.0, msg=None):
        self.assertIsNotNone(grid, msg)
        self.assertAlmostEqual(grid.scale, scale, msg=msg)
        # within the strip's margin of the real corner (3/8 of a slot)
        tol = il.GRID_MARGIN * il.SLOT * scale
        self.assertLessEqual(abs(grid.x - corner[0]), tol, msg)
        self.assertLessEqual(abs(grid.y - corner[1]), tol, msg)

    def assertStripHoldsGrid(self, rect, corner, scale=1.0):
        x, y, w, h = rect
        gw, gh = il.GRID_COLS * il.SLOT * scale, il.GRID_ROWS * il.SLOT * scale
        self.assertLessEqual(x, corner[0])
        self.assertLessEqual(y, corner[1])
        self.assertGreaterEqual(x + w, corner[0] + gw - 1)
        self.assertGreaterEqual(y + h, corner[1] + gh - 1)

    def test_stock_layout(self):
        for name in ("rig_items.png", "rig_full_page.png"):
            with self.subTest(name):
                grid, rect, source = locate(window(name), TABS)
                self.assertEqual(source, "grid")
                self.assertGrid(grid, GRID)
                self.assertStripHoldsGrid(rect, GRID)

    def test_other_button_layouts(self):
        for name in ("rig_items.png", "rig_full_page.png"):
            for layout, (win, tabs, corner) in layouts(window(name)).items():
                with self.subTest(f"{name}: {layout}"):
                    grid, rect, source = locate(win, tabs)
                    self.assertEqual(source, "grid")
                    self.assertGrid(grid, corner, msg=layout)
                    self.assertStripHoldsGrid(rect, corner)

    def test_tabs_below_the_grid_were_not_readable_before(self):
        """What the old rule made of buttons under the grid: a strip below
        the grid, or the fixed strip."""
        win, tabs, corner = layouts(window("rig_items.png"))["2 below"]
        cfg = {f"inv_page_{p}_pos": list(v) for p, v in tabs.items()}
        rect, source = il.strip_rect(cfg, 800, 600)
        self.assertFalse(source == "tabs" and rect[1] <= corner[1])

    def test_display_scaling(self):
        """A game that does not handle Windows display scaling is enlarged
        by it: 40 px slots at 125 %, 48 at 150 % ..."""
        base = window("rig_items.png")
        for scale in il.UI_SCALES[1:]:
            with self.subTest(scale=scale):
                win = cv2.resize(base, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
                tabs = {p: (int(round(x * scale)), int(round(y * scale))) for p, (x, y) in TABS.items()}
                corner = (GRID[0] * scale, GRID[1] * scale)
                grid, rect, source = locate(win, tabs)
                self.assertEqual(source, "grid")
                self.assertGrid(grid, corner, scale)
                self.assertStripHoldsGrid(rect, corner, scale)

    def test_closed_inventory_keeps_the_old_rule(self):
        grid, rect, source = locate(window("rig_closed.png"), TABS)
        self.assertIsNone(grid)
        self.assertEqual((rect, source), il.strip_rect({f"inv_page_{p}_pos": list(v) for p, v in TABS.items()},
                                                       800, 600))

    def test_search_can_be_switched_off(self):
        _, rect, source = locate(window("rig_items.png"), TABS, inventory_grid_search=False)
        self.assertEqual(source, "tabs")

    def test_the_grid_is_looked_for_once(self):
        win = window("rig_items.png")
        cfg = {f"inv_page_{p}_pos": list(v) for p, v in TABS.items()}
        grabs = []

        def grab(x, y, w, h):
            grabs.append((x, y, w, h))
            return win[y:y + h, x:x + w]

        locator = il.GridLocator()
        first = locator.strip(cfg, 800, 600, grab)
        for _ in range(5):
            self.assertEqual(locator.strip(cfg, 800, 600, grab), first)
        self.assertEqual(len(grabs), 1)
        locator.forget()
        self.assertEqual(locator.strip(cfg, 800, 600, grab), first)
        self.assertEqual(len(grabs), 2)

    def test_not_found_is_retried_later(self):
        closed, items = window("rig_closed.png"), window("rig_items.png")
        cfg = {f"inv_page_{p}_pos": list(v) for p, v in TABS.items()}
        shown = [closed]
        locator = il.GridLocator(retry=0.0)
        _, source = locator.strip(cfg, 800, 600, lambda x, y, w, h: shown[0][y:y + h, x:x + w])
        self.assertEqual(source, "tabs")
        shown[0] = items                                   # the player opened the inventory
        _, source = locator.strip(cfg, 800, 600, lambda x, y, w, h: shown[0][y:y + h, x:x + w])
        self.assertEqual(source, "grid")

    def test_a_grid_far_from_the_tabs_is_not_taken(self):
        """Tabs set somewhere else (not on this inventory): the grid next to
        nothing is not taken for theirs."""
        grid, _, source = locate(window("rig_items.png"), {1: (60, 60), 2: (140, 60)})
        self.assertIsNone(grid)
        self.assertNotEqual(source, "grid")


if __name__ == "__main__":
    unittest.main()
