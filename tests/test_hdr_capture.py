"""Captures of a game on a Windows HDR desktop. An SDR game read back as an
8-bit SDR picture comes out washed out (black lifted, white lowered, paler),
over-exposed (the "SDR content brightness" slider) or over-saturated (sRGB
stretched to a wide-gamut panel), depending on the capture path; none of the
capture APIs documents what it does. These model those effects on real
fixtures; what must not happen is a wrong action (an item read as another, a
piece read as another, a bite that is not there); what should still work is
listed per detector.

Minigame: the stock fish colors fail under every effect; the bot learns the
panel and the fish from the screen (tested in the simulator, 2026-11-30:
6/6 games won washed out, over-exposed and over-saturated, 5/6 with lighter
mid-tones). The jigsaw board: tests/test_jigsaw_levels.py."""

import glob
import json
import os
import re
import unittest
import unittest.mock

import cv2
import numpy as np

from _stubs import install, ROOT

install()

import quest_dialog  # noqa: E402
from bite_bubble import AppearWatch, StillShape, find_bite_bubble  # noqa: E402
from fish_detector import RING_RED, RING_WHITE, ring_color  # noqa: E402
from jigsaw_detector import JigsawDetector  # noqa: E402
from test_real_client_rescaled import LABELS as RESCALED, image as rescaled_image, inventory_bot  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures")


def lut(img, f):
    return cv2.LUT(img, np.clip([f(v / 255.0) * 255 for v in range(256)], 0, 255).astype(np.uint8))


def saturation(img, k):
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    hsv[..., 1] *= k
    return cv2.cvtColor(np.clip(hsv, 0, 255).astype(np.uint8), cv2.COLOR_HSV2BGR)


def washed(black, white, sat):
    return lambda img: saturation(lut(img, lambda v: black + (white - black) * v), sat)


EFFECTS = {
    "washed mild": washed(0.05, 0.93, 0.88),
    "washed": washed(0.10, 0.86, 0.78),
    "washed strong": washed(0.16, 0.80, 0.65),
    "over-exposed x1.3": lambda img: lut(img, lambda v: v * 1.3),
    "over-exposed x1.6": lambda img: lut(img, lambda v: v * 1.6),
    "lighter mid-tones": lambda img: lut(img, lambda v: v ** 0.75),
    "over-saturated": lambda img: saturation(img, 1.3),
}


class HeldPieceTests(unittest.TestCase):
    """A piece the bot cannot name is discarded: 2.0.6 named 1-4 of 8 held
    pieces on washed-out captures (the rest went to the bin)."""

    def test_pieces_are_named_and_never_mixed_up(self):
        board = cv2.imread(os.path.join(FIX, "jigsaw_grid", "client1_empty_board.png"))
        for effect, fx in EFFECTS.items():
            right = 0
            # the bot has found the puzzle window (same capture) before it
            # looks at a held piece: its frame told the capture's levels
            det = JigsawDetector({})
            det.detect_grid(fx(board.copy()))
            for t, lab in RESCALED["held"].items():
                frame = fx(rescaled_image(f"held_{float(t):07.2f}.png"))
                x, y, w, h = lab["box"]
                for point in ((x + w // 2, y + h // 2), (x + 1, y + h // 2)):
                    got = det.detect_cursor_piece(frame, point).piece_id
                    self.assertIn(got, (None, lab["piece"]), (effect, t))
                    right += got == lab["piece"]
            with self.subTest(effect=effect):
                self.assertGreaterEqual(right, 14, effect)          # of 16


    def test_normal_captures_never_take_the_second_pass(self):
        """On a normal capture an unsure sample is a mixed one: leveling it
        named a yellow piece orange on the rig. The second pass needs the
        puzzle frame to have shown lifted levels."""
        det = JigsawDetector({})
        det.detect_grid(cv2.imread(os.path.join(FIX, "jigsaw_grid", "client1_empty_board.png")))
        self.assertIsNone(det.levels)
        called = []
        det._level_piece_colors = lambda *a: called.append(1) or a[0]
        for t, lab in RESCALED["held"].items():
            frame = washed(0.0, 1.0, 0.6)(rescaled_image(f"held_{float(t):07.2f}.png"))   # pale pieces
            x, y, w, h = lab["box"]
            det.detect_cursor_piece(frame, (x + w // 2, y + h // 2))
        self.assertEqual(called, [])


class GoldenTunaTests(unittest.TestCase):
    """The tuna dialog was found by pure black letterbox bars and fixed
    gray levels: washed out it was never found."""

    def test_dialog_found_under_every_effect(self):
        for effect, fx in EFFECTS.items():
            for name, want in (("dialog_open_800x600.png", 3), ("ok_page_800x600.png", 1),
                               ("dialog_open_hover_cut_800x600.png", 3), ("normal_hud_800x600.png", None),
                               ("closing_letterbox_800x600.png", None)):
                with self.subTest(effect=effect, frame=name):
                    found = quest_dialog.find(fx(cv2.imread(os.path.join(FIX, "golden_tuna", name))))
                    if want is None:
                        self.assertIsNone(found)
                    else:
                        self.assertIsNotNone(found)
                        self.assertEqual(len(found.bars), want)


class InventoryTests(unittest.TestCase):
    """Empty slots and items of a real client (Italian, tests/fixtures/
    real_client_rescaled) read the same under every effect."""

    def test_empty_slots_and_items(self):
        lay = RESCALED["inventory_layout"]
        tabs = {int(p): tuple(v) for p, v in lay["tabs"].items()}
        x0, y0 = lay["first_slot_center"]
        s = lay["slot"]
        for effect, fx in EFFECTS.items():
            for t, lab in RESCALED["inventory"].items():
                with self.subTest(effect=effect, frame=t):
                    frame = fx(rescaled_image(f"inventory_{float(t):07.2f}.png"))
                    bot = inventory_bot(frame, tabs)
                    rect = bot._inventory_rect()
                    strip = bot.capture_inventory_area()
                    got = {(int(round((cy + rect[1] - y0) / s)) + 1, int(round((cx + rect[0] - x0) / s)) + 1)
                           for cx, cy in bot._scan_empty_slots(strip)}
                    self.assertEqual(got, {tuple(e) for e in lab["empty"]})
                    for col, name in lab["row1"].items():
                        x, y = x0 + (int(col) - 1) * s - rect[0], y0 - rect[1]
                        match = bot.identify_item_in_inventory(
                            strip, roi=(max(0, x - 22), max(0, y - 22), x + 22, y + 22), fresh=True)
                        self.assertIn(None if match is None else match[0], (None, name))


class RingTests(unittest.TestCase):
    def test_ring_color_is_never_the_other_one(self):
        with open(os.path.join(FIX, "real_client", "labels.json")) as f:
            center = json.load(f)["ring"]["center_from_top_left"]
        red = {"0358", "0434", "1111", "1314", "1413", "1557", "2054"}
        white = {"0231", "0336", "0390", "0479", "0867"}
        for effect, fx in EFFECTS.items():
            for frame in sorted(red | white):
                panel = fx(cv2.imread(os.path.join(FIX, "real_client", f"panel_{frame}.png")))
                want = RING_RED if frame in red else RING_WHITE
                with self.subTest(effect=effect, frame=frame):
                    self.assertIn(ring_color(panel, center, 67), (want, "?"))


class ClassicBubbleTests(unittest.TestCase):
    """The rig's bite sequences (tests/fixtures/classic_views): no bite
    before the bubble, and the bubble seen under every effect but one."""

    def test_bite_sequences(self):
        with open(os.path.join(FIX, "classic_views", "labels.json")) as f:
            labels = json.load(f)["sequences"]
        # Every effect since the appear check measures a bubble's gain against
        # the headroom left (bite_bubble.APPEAR_GAIN_SHARE): over-exposed x1.6
        # missed all snow bites before.
        for effect, fx in EFFECTS.items():
            for name in ("water_far", "water_far_1280", "snow_far", "snow_125", "snow_150", "real_bite",
                         "snowflake_falling"):
                lab = labels[name]
                w, h = lab["window"]
                left = w // 2 - 125 + lab["strip_x"]
                files = sorted(glob.glob(os.path.join(FIX, "classic_views", name, "*.png")))
                watch, still = AppearWatch(), StillShape()
                hits = []
                for i, f in enumerate(files):
                    t = float(re.findall(r"_([0-9.]+)\.png$", f)[0])
                    img = fx(cv2.imread(f))
                    shape = still.feed(find_bite_bubble(img, w, h, left), t)
                    if watch.feed(img, w, h, left, now=t) or shape:
                        hits.append(i)
                with self.subTest(effect=effect, sequence=name):
                    start = lab["bubble_from"]
                    if start is None:
                        self.assertEqual(hits, [])
                    else:
                        self.assertTrue(all(i >= start for i in hits), hits)
                        if not (name == "snow_far" and effect == "lighter mid-tones"):
                            self.assertTrue(hits)      # (half hidden on snow, far, lighter: missed)


def hdr_desktop_copy(img, white_nits=200.0):
    """A desktop copy (BitBlt) of an SDR picture under Windows HDR: linear
    light times the SDR white level / 80 nits, clipped (bitblt-hdr)."""
    k = white_nits / 80.0

    def f(v):
        lin = v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
        lin = min(1.0, lin * k)
        return lin * 12.92 if lin <= 0.0031308 else 1.055 * lin ** (1 / 2.4) - 0.055
    return lut(img, f)


class _HdrNative:
    def __init__(self, hdr=True, white=200.0):
        self.info = {"device": "DISPLAY1", "hdr": hdr, "sdr_white_nits": white}

    def display_color(self, hwnd):
        return self.info

    def screen_capture_reliable(self):
        return True


class HdrCaptureTests(unittest.TestCase):
    """Windows HDR: the desktop copy (mss, BitBlt of the screen) of the SDR
    game comes out too bright; the window's own render does not. Under HDR the
    render is adopted when it is the same picture, darker, and is then read
    for every capture, the window in front included."""

    def setUp(self):
        import screen_capture
        from test_capture_and_jigsaw import Harness
        self.sc = screen_capture
        self.game = cv2.imread(os.path.join(FIX, "real_classic", "bite_1.png"))
        self._patch = unittest.mock.patch.object(screen_capture.platforms, "native", _HdrNative())
        self._patch.start()
        self.h = Harness()
        self.h.window_frame = cv2.cvtColor(self.game, cv2.COLOR_BGR2BGRA)
        self.h.screen_frame = hdr_desktop_copy(self.game)
        self.h.wm.get_window_rect = lambda: (0, 0, self.game.shape[1], self.game.shape[0])

    def tearDown(self):
        self._patch.stop()

    def test_render_is_read_for_every_capture_under_hdr(self):
        self.assertTrue(self.h.cap.verify())
        self.assertTrue(self.h.cap.prefer_render)
        got = self.h.cap.grab(0, 0, 100, 80)       # in front: still the render, not the bright copy
        self.assertTrue(np.array_equal(got, self.game[:80, :100]))
        self.assertTrue(any("HDR" in m for m in self.h.logs))

    def test_without_hdr_a_brighter_copy_is_not_explained_away(self):
        self.h.cap._color_checked = False
        self.sc.platforms.native.info["hdr"] = False
        self.assertFalse(self.h.cap.verify())
        self.assertFalse(self.h.cap.prefer_render)

    def test_another_picture_is_not_taken_for_a_brighter_one(self):
        other = cv2.imread(os.path.join(FIX, "real_classic", "elaris_nobite_quiet.png"))
        other = cv2.resize(other, (self.game.shape[1], self.game.shape[0]))
        self.h.screen_frame = hdr_desktop_copy(other)
        self.assertFalse(self.h.cap.verify())

    def test_black_render_under_hdr_warns_once_checks_run_out(self):
        self.h.window_frame = np.zeros_like(self.h.window_frame)
        for _ in range(self.sc.WindowCapture._VERIFY_ATTEMPTS):
            self.assertFalse(self.h.cap.verify())
        self.assertFalse(self.h.cap.window_trusted)
        self.assertTrue(any("Windows HDR is on" in m and "Turn HDR off" in m for m in self.h.logs), self.h.logs)

    def test_slider_levels_all_count_as_brighter(self):
        for nits in (120, 200, 300, 480):
            with self.subTest(nits=nits):
                self.assertIsNotNone(self.sc.brighter_by_tone(hdr_desktop_copy(self.game, nits), self.game))
        self.assertIsNone(self.sc.brighter_by_tone(self.game, self.game))


if __name__ == "__main__":
    unittest.main()
