"""The jigsaw board read through captures that come out brighter or washed
out (gamma, +brightness, SDR content on a Windows HDR desktop): the empty
cell and crate slot limits are fixed gray levels, and 2.0.6 read every empty
cell as filled at gamma 0.6 or +40 brightness. The puzzle window's frame
(never covered, known from its template) gives the capture's tone curve;
the board is read through its inverse (JigsawDetector._calibrate_levels)."""

import os
import unittest

import cv2
import numpy as np

from _stubs import install, ROOT

install()

from jigsaw_detector import JigsawDetector  # noqa: E402

GRID_DIR = os.path.join(ROOT, "tests", "fixtures", "jigsaw_grid")
BOARDS = ("client1_empty_board.png", "client2_full_board.png", "puzzle_empty.png",
          "held_piece_over_frame.png", "red_frame.png")


def lut(img, f):
    return cv2.LUT(img, np.clip([f(v / 255.0) * 255 for v in range(256)], 0, 255).astype(np.uint8))


def washed(img, black, white, sat):
    out = lut(img, lambda v: black + (white - black) * v)
    hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV).astype(np.float32)
    hsv[..., 1] *= sat
    return cv2.cvtColor(np.clip(hsv, 0, 255).astype(np.uint8), cv2.COLOR_HSV2BGR)


CHANGES = {
    "gamma 0.6": lambda i: lut(i, lambda v: v ** 0.6),
    "brightness +40": lambda i: cv2.add(i, np.full_like(i, 40)),
    "washed out": lambda i: washed(i, 0.12, 0.85, 0.75),
    "gamma 1.4": lambda i: lut(i, lambda v: v ** 1.4),
    "darker x0.7": lambda i: (i * 0.7).astype(np.uint8),
}


def read(img):
    det = JigsawDetector({})
    grid = det.detect_grid(img)
    assert grid.grid_found
    slots = det.detect_crate_slots(img, grid)
    return set(grid.filled_cells), (slots.available, slots.missing), det


class CaptureLevelTests(unittest.TestCase):
    def test_board_reads_the_same_under_capture_changes(self):
        for name in BOARDS:
            base = cv2.imread(os.path.join(GRID_DIR, name))
            cells, slots, det = read(base)
            for change, fn in CHANGES.items():
                with self.subTest(board=name, change=change):
                    got_cells, got_slots, _ = read(fn(base.copy()))
                    self.assertLessEqual(len(got_cells ^ cells), 0 if "full" in name or "frame" in name else 1)
                    self.assertEqual(got_slots, slots)

    def test_plain_captures_are_read_as_they_are(self):
        for name in ("client1_empty_board.png", "puzzle_empty.png"):
            _, _, det = read(cv2.imread(os.path.join(GRID_DIR, name)))
            self.assertIsNone(det.levels)

    def test_a_lifted_capture_gets_a_curve(self):
        base = cv2.imread(os.path.join(GRID_DIR, "client1_empty_board.png"))
        _, _, det = read(CHANGES["brightness +40"](base))
        self.assertIsNotNone(det.levels)
        self.assertLess(int(det.levels[100]), 100)         # brought back down


if __name__ == "__main__":
    unittest.main()
