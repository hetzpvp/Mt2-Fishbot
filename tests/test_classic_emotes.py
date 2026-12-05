"""Other emoticons over the head are no classic bite.

Every emoticon of the game is drawn in the same white speech bubble as the
fishing bite (emoticon 11). In the chaos run of 2026-12-04
(tests/realclient/test_chaos_classic.py) a character showing emotes every
few seconds "caught" 44 fish with 23 worms: every false bite ~3 s after one
of its emotes, seen by the bubble shape or the bubble picture.

tests/fixtures/real_classic/emotes: frames of the test rig's classic client
(tools/realclient/record_emotes.py) on which the bot without the emoticon
check saw a bite, one per emoticon and camera distance; 11 = the real bite.
"""

import json
import os
import unittest

import cv2
import numpy as np

from _stubs import install, ROOT

install()

import bite_bubble  # noqa: E402
from bite_bubble import find_bite_bubble, other_emote  # noqa: E402
from fishing_bot import FishingBot  # noqa: E402
from test_review_fixes import quiet_bot  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "real_classic", "emotes")
with open(os.path.join(FIXTURES, "labels.json")) as _f:
    LABELS = json.load(_f)["emoticon"]
REAL = os.path.join(ROOT, "tests", "fixtures", "real_classic")
with open(os.path.join(REAL, "labels.json")) as _f:
    _REAL = json.load(_f)


def strip_of(name):
    img = cv2.imread(os.path.join(FIXTURES, name))
    assert img is not None, name
    return img


class EmoteBubbleTests(unittest.TestCase):
    def setUp(self):
        FishingBot._classic_fish_scaled_cache = None
        FishingBot._classic_fish_last_scale = None

    tearDown = setUp

    def _bite_seen(self, strip, win=(800, 600)):
        _, bot, _ = quiet_bot({"classic_fishing_delay": 0.0})
        bot.capture_window_region = lambda *_a, **_k: strip
        bot._last_frame_usable = True
        bot.window_manager.get_window_rect = lambda: (0, 0) + tuple(win)
        return bot.wait_for_classic_fish(timeout=0.25), bot

    def test_references_are_shipped(self):
        refs = bite_bubble._load_emote_refs()
        self.assertEqual(sorted(refs), list(range(12)))

    def test_other_emoticons_are_no_bite(self):
        others = {n: e for n, e in LABELS.items() if e != 11}
        self.assertGreaterEqual(len(set(others.values())), 11)
        for name, emote in others.items():
            with self.subTest(name=name, emoticon=emote):
                seen, bot = self._bite_seen(strip_of(name))
                self.assertFalse(seen)
                self.assertGreater(bot._other_emotes, 0)

    def test_the_bite_still_is_one(self):
        bites = [n for n, e in LABELS.items() if e == 11]
        self.assertGreaterEqual(len(bites), 6)
        for name in bites:
            with self.subTest(name):
                self.assertTrue(self._bite_seen(strip_of(name))[0])

    def test_the_bite_under_other_looks(self):
        looks = {
            "darker": lambda f: (f * 0.6).astype(np.uint8),
            "gamma 1.6": lambda f: cv2.LUT(f, np.clip(((np.arange(256) / 255.0) ** 1.6) * 255, 0, 255)
                                           .astype(np.uint8)),
            "blur 3": lambda f: cv2.blur(f, (3, 3)),
            "jpeg 30": lambda f: cv2.imdecode(cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 30])[1], 1),
        }
        for name in [n for n, e in LABELS.items() if e == 11 and "z1.0" in n]:
            for look, fn in looks.items():
                with self.subTest(name=name, look=look):
                    self.assertTrue(self._bite_seen(fn(strip_of(name)))[0])

    def test_other_servers_bites_are_not_taken_for_emoticons(self):
        """Elaris draws its bite mirrored and shaded: by the pictures alone
        it looks more like "money" than like the stock bite. Its cyan fish
        keeps it a bite, also blurred and darker."""
        for name, bite in _REAL["bite"].items():
            if not bite:
                continue
            w, h = _REAL.get("window", {}).get(name, (800, 600))
            for look, fn in (("plain", lambda f: f), ("blur 5", lambda f: cv2.blur(f, (5, 5))),
                             ("darker", lambda f: (f * 0.6).astype(np.uint8))):
                img = fn(cv2.imread(os.path.join(REAL, name)))
                bub = find_bite_bubble(img, w, h, w // 2 - 125)
                if bub is None:
                    continue
                with self.subTest(name=name, look=look):
                    other, scores = other_emote(img, bub["x"], bub["y"], bub["w"], bub["h"])
                    self.assertIsNone(other, scores)

    def test_a_chat_line_coming_up_is_no_bubble(self):
        """Chaos run 2026-12-04: "anyone selling fish?" came up under the
        cyan name tag; a few of its letters passed as a bubble popping in,
        with changed cyan next to them: a catch with no bite. Before the line
        came, the same rows showed water (here: water from higher up)."""
        from bite_bubble import AppearWatch
        frame = strip_of("chat_line_appears.png")
        before = frame.copy()
        before[236:252] = frame[150:166]
        watch = AppearWatch()
        for k in range(6):
            watch.feed(before, 800, 600, 275, now=k * 0.3)
        for k in range(4):
            self.assertIsNone(watch.feed(frame, 800, 600, 275, now=2.0 + k * 0.06))

    def test_gray_capture_vetoes_nothing(self):
        """Without colour there is no fish to go by: no veto (as before)."""
        name = next(n for n, e in LABELS.items() if e == 9)
        gray = cv2.cvtColor(cv2.cvtColor(strip_of(name), cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        self.assertIsNone(other_emote(gray, 100, 190, 30, 30)[0])

    def test_no_references_no_veto(self):
        old = bite_bubble._emote_refs
        try:
            bite_bubble._emote_refs = {}
            name = next(n for n, e in LABELS.items() if e == 9)
            self.assertIsNone(other_emote(strip_of(name), 100, 190, 30, 30)[0])
        finally:
            bite_bubble._emote_refs = old


if __name__ == "__main__":
    unittest.main()
