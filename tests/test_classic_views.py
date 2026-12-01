"""The classic bite bubble seen from other camera distances and on snow
(tests/fixtures/classic_views, recorded on the test rig's classic instance,
2026-11-30).

The bubble is drawn in the world above the character, so its size on screen
follows the camera's distance (0.053 of the window height at the login
distance, 0.028-0.032 wheeled out to the game's limit, 0.10 at half the
distance), and the farther the camera, the lower it sits: the name tags,
drawn a fixed number of pixels above the head, then cover its lower half.
On snow the gaps between the letters are as bright as the bubble. The shape
check (find_bite_bubble) takes a whole bubble down to 0.026 of the height;
AppearWatch finds one that is half hidden, by its appearing."""

import glob
import json
import os
import re
import time
import unittest

import cv2
import numpy as np

from _stubs import install, ROOT

install()

from bite_bubble import AppearWatch, find_bite_bubble  # noqa: E402
from fishing_bot import FishingBot  # noqa: E402
from test_review_fixes import quiet_bot  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "classic_views")
with open(os.path.join(FIXTURES, "labels.json")) as _f:
    LABELS = json.load(_f)
SEQUENCES = LABELS["sequences"]


def sequence(name):
    """[(seconds, strip cut)] and its label."""
    files = sorted(glob.glob(os.path.join(FIXTURES, name, "*.png")))
    return [(float(re.findall(r"_([0-9.]+)\.png$", f)[0]), cv2.imread(f)) for f in files], SEQUENCES[name]


def replay(name, watch=None):
    """Feeds a sequence to an AppearWatch; returns the index of each frame it
    reported a bubble on."""
    frames, label = sequence(name)
    w, h = label["window"]
    crop_left = w // 2 - 125 + label["strip_x"]
    watch = watch or AppearWatch()
    return [i for i, (t, img) in enumerate(frames) if watch.feed(img, w, h, crop_left, now=t)]


class AppearWatchTests(unittest.TestCase):
    def test_half_hidden_and_snowy_bubbles_are_seen_appearing(self):
        for name in ("snow_far", "snow_125", "snow_150", "water_far", "water_far_1280", "real_bite"):
            with self.subTest(name):
                hits = replay(name)
                start = SEQUENCES[name]["bubble_from"]
                self.assertTrue(hits, f"{name}: the bubble was never seen appearing")
                self.assertGreaterEqual(min(hits), start, f"{name}: a bubble before it appeared")
                # within 0.15 s of its first frame
                frames, _ = sequence(name)
                self.assertLessEqual(frames[min(hits)][0] - frames[start][0], 0.15)

    def test_a_falling_snowflake_is_not_a_bite(self):
        """A big snowflake near the camera, a white disc as large as a far
        bubble, falls past the cyan name tag letters: it moves."""
        self.assertEqual(replay("snowflake_falling"), [])

    def test_the_cast_itself_is_not_a_bite(self):
        self.assertEqual(replay("cast_landing"), [])

    def test_a_turned_camera_starts_over(self):
        """Everything changes at once (the player turned the camera during a
        pause): what changed is not a bubble appearing."""
        water, label = sequence("water_far")
        snow, _ = sequence("snow_far")
        watch = AppearWatch()
        w, h = label["window"]
        left = w // 2 - 125 + label["strip_x"]
        start = label["bubble_from"]
        for t, img in water[:start]:
            self.assertIsNone(watch.feed(img, w, h, left, now=t))
        t0 = water[start - 1][0]
        for t, img in snow[:SEQUENCES["snow_far"]["bubble_from"]]:
            self.assertIsNone(watch.feed(img, w, h, left, now=t0 + 0.05 + t))

    def test_the_shape_check_alone_misses_the_snow_ones(self):
        """Why the second cue is needed: half under a name tag on snow, no
        bubble shape."""
        frames, label = sequence("snow_far")
        w, h = label["window"]
        left = w // 2 - 125 + label["strip_x"]
        self.assertFalse(any(find_bite_bubble(img, w, h, left) for _, img in frames))


class ShapeCheckDistanceTests(unittest.TestCase):
    def test_a_far_bubble_over_water_is_a_bubble_shape(self):
        for name in ("water_far", "water_far_1280"):
            with self.subTest(name):
                frames, label = sequence(name)
                w, h = label["window"]
                left = w // 2 - 125 + label["strip_x"]
                start = label["bubble_from"]
                self.assertFalse(any(find_bite_bubble(img, w, h, left) for _, img in frames[:start]))
                found = [find_bite_bubble(img, w, h, left) for _, img in frames[start:]]
                self.assertTrue(any(found), name)
                self.assertTrue(all(f["size"] < 0.04 for f in found if f))   # below 2.0.6's floor

    def test_a_near_bubble_is_not_too_big(self):
        strip = cv2.imread(os.path.join(FIXTURES, "half_distance.png"))
        found = find_bite_bubble(strip, 800, 600, 275)
        self.assertIsNotNone(found)
        self.assertGreater(found["size"], 0.10)                         # above 2.0.6's limit


class BiteWaitTests(unittest.TestCase):
    """The bot's bite wait on the snow sequence, polled in real time."""

    def setUp(self):
        FishingBot._classic_fish_scaled_cache = None
        FishingBot._classic_fish_last_scale = None

    tearDown = setUp

    def _wait(self, name):
        frames, label = sequence(name)
        w, h = label["window"]
        _, bot, _ = quiet_bot({"classic_fishing_delay": 0.0})
        bot._last_frame_usable = True
        # the bot asks for its strip; it gets the cut placed in a gray strip
        pad = np.full((h // 2, 250, 3), 90, np.uint8)
        x0, y0 = label["strip_x"], label["strip_y"]
        start = time.perf_counter()

        def capture(*_a, **_k):
            t = time.perf_counter() - start
            img = next((f for ft, f in reversed(frames) if ft <= t), frames[0][1])
            out = pad.copy()
            out[y0:y0 + img.shape[0], x0:x0 + img.shape[1]] = img
            return out

        bot.capture_window_region = capture
        bot.window_manager.get_window_rect = lambda: (0, 0, w, h)
        found = bot.wait_for_classic_fish(timeout=frames[-1][0] + 0.3)
        start_at = label["bubble_from"]
        return found, time.perf_counter() - start, None if start_at is None else frames[start_at][0]

    def test_the_bot_sees_the_bite_on_snow(self):
        found, at, bubble = self._wait("snow_far")
        self.assertTrue(found)
        self.assertGreaterEqual(at, bubble)

    def test_the_bot_waits_through_a_falling_snowflake(self):
        found, _, _ = self._wait("snowflake_falling")
        self.assertFalse(found)


if __name__ == "__main__":
    unittest.main()
