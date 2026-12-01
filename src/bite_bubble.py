"""The classic bite bubble found by its shape and colours, not by a picture.

When a fish bites in classic fishing the game shows a white speech bubble
with a hook and a small cyan fish above the character's head. Matching a
picture of it (classic_fish.jpg, classic_fish_bubble.png) depends on how a
server draws it: Elaris (diag 20261129_233338) draws the icon mirrored, a
little larger and shaded differently, and the bubble picture scored only
0.73-0.75 there (acceptance 0.7); the icon picture 0.58-0.65, so 2.0.5
missed every bite on that server.

What every bubble seen so far shares (rig 800x600, Elaris 1024x768):

- a white, round blob about 4.7 % of the window height across
  (29 px at 600, 36-40 px at 807),
- on the horizontal centre of the window (the camera follows the
  character, the bubble sits above its head),
- with the icon inside: something not white (solidity under 0.95) and
  cyan pixels (the fish) with white all around them,
- clearly brighter than what is around it.

The moon, a white glow, snowflakes, name tags and the title bar are white
too, but on their own none of them holds cyan pixels; the moon and the glow
are full discs (solidity 0.96-0.98). The name tag below the character can
bring cyan, though: a title like "Chivalric" (the test rig) is cyan text.
In the first real-client run of this check (2026-11-30) that made false
bites: gray water around the letters at the dimmest cut, about a second
after every cast, and snowflakes drifting onto the tag line. A bubble is
brighter than what is around it (MIN_CONTRAST), as big as a bubble
(MIN_SIZE) and holds its fish inside, not at its edge (MIN_ENCLOSED_CYAN).

The white level is not fixed: a dark or bright client moves the bubble's
white, and a background as bright as the disc merges with it. So the blob is
looked for at several cuts, from bright to dim, and the first that gives a
bubble wins. Checked on 83,520 versions of 290 real frames (the
tests/fixtures/real_classic ones and the Elaris recording, among them the
name tag and snowflake frames of 2026-11-30) at scale 0.6-2.2x, gamma
0.6-1.6, 0.6-1.0x brightness, blur and JPEG 30: no false bite in any of
them. On windows 600 px tall and more the shape alone sees 91 % of the bite
frames on uncompressed captures (2,304 of 2,538) and 82 % on JPEG-30
copies; of the Elaris bite (15 frames) at least one frame in 247 of 252
versions. The size-checked picture match beside it (wait_for_classic_fish)
covers the rest: blurred, gray and very dark captures and the fading bubble.
"""

from typing import Optional

import cv2
import numpy as np

# White levels tried, brightest first (min channel of a pixel).
WHITE_CUTS = (225, 190, 150, 115, 85)
# A white pixel is gray: max - min channel at most this.
MAX_WHITE_SATURATION = 50
# Bubble size, as a share of the window height. The bubble is drawn in the
# world, so it shrinks as the camera moves away (measured on the test rig,
# 2026-11-30): 0.053 at the login distance, 0.038 / 0.033 at 1.25x / 1.5x
# the distance, 0.028-0.032 with the camera wheeled out to the game's limit,
# 0.10 at half the distance. Snowflakes on the name tag line (0.025-0.038)
# fail the cyan and contrast checks: 0 false bites in 2,828 real frames
# without a bubble (rig recordings at every distance, with falling snow) and
# in every fixture at 0.026.
MIN_SIZE = 0.026
MAX_SIZE = 0.16
# Width / height of the blob (the bubble's tail makes it a little taller).
MIN_ASPECT = 0.7
MAX_ASPECT = 1.4
# Its centre at most this share of the window width from the window centre.
MAX_CENTRE_OFFSET = 0.06
# White share of the blob's convex hull: the icon leaves holes (real
# bubbles 0.57-0.88), a full disc (moon, glow) has none (0.96-0.98).
MIN_SOLIDITY = 0.55
MAX_SOLIDITY = 0.95
# Share of the hull that is cyan, the fish (real bubbles 0.064-0.133).
MIN_CYAN = 0.03
# The bubble stands out: the median white of the blob at least this many
# times the brightest tenth of a ring around it (a quarter of its size
# wide). Real bubbles 1.56 and more in 99 % of the sweep (8 on a clean
# capture); gray water around cyan name tag letters, which passes every
# other check at the dimmest cut, 1.05-1.15 (real-client run 2026-11-30).
MIN_CONTRAST = 1.3
RING_WIDTH = 0.25
# The fish is inside the bubble: share of its cyan pixels with blob white
# above, below, left and right of them. Real bubbles 0.6-1.0 at every cut
# below the brightest; a snowflake or a pale patch on the name tag line
# takes the tag's cyan letters at its edge, with water below them (0.0-0.47).
MIN_ENCLOSED_CYAN = 0.6

_CLOSE = np.ones((3, 3), np.uint8)
_JOIN = np.ones((7, 3), np.uint8)    # rows x cols: joins parts above and below a text line


def find_bite_bubble(frame_bgr: np.ndarray, win_w: float, win_h: float,
                     crop_left: float = 0) -> Optional[dict]:
    """The bite bubble in ``frame_bgr``, a part of the game window that
    starts ``crop_left`` px from its left edge (a window ``win_w`` x
    ``win_h`` px). Returns where it is and what was measured, or None.

    Runs on every poll of the bite wait: the white mask is built per cut on
    uint8 planes, the components are filtered on their stats in numpy, and
    only the few left are looked at closely (1-6 ms on a 250x400 to 335x540
    strip, quiet frames the slowest)."""
    if frame_bgr is None or frame_bgr.ndim != 3 or frame_bgr.shape[2] < 3 or win_h <= 0:
        return None
    b, g, r = cv2.split(np.ascontiguousarray(frame_bgr[..., :3]))
    mn = cv2.min(cv2.min(b, g), r)
    grayish = cv2.subtract(cv2.max(cv2.max(b, g), r), mn) <= MAX_WHITE_SATURATION
    lo, hi = MIN_SIZE * win_h, MAX_SIZE * win_h
    min_white = lo * lo * 0.4
    centre = win_w / 2 - crop_left
    max_off = MAX_CENTRE_OFFSET * win_w
    for cut in WHITE_CUTS:
        white = ((mn >= cut) & grayish).view(np.uint8)
        if cv2.countNonZero(white) < min_white:
            continue
        # the icon's 1-2 px lines cut the disc into parts: close them
        closed = cv2.morphologyEx(white, cv2.MORPH_CLOSE, _CLOSE)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
        if n <= 1:
            continue
        xs, ys, ws, hs = (stats[1:, k].astype(np.float64) for k in range(4))
        big = np.maximum(ws, hs)
        keep = ((big >= lo) & (big <= hi) & (ws >= MIN_ASPECT * hs) & (ws <= MAX_ASPECT * hs)
                & (np.abs(xs + ws / 2 - centre) <= max_off))
        for i in np.flatnonzero(keep) + 1:
            x, y, w, h, area = (int(v) for v in stats[i])
            comp = (labels[y:y + h, x:x + w] == i).astype(np.uint8)
            contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            hull = np.zeros_like(comp)
            cv2.drawContours(hull, [cv2.convexHull(np.vstack(contours))], -1, 1, -1)
            inside = hull.astype(bool)
            hull_area = int(inside.sum())
            if hull_area == 0:
                continue
            solidity = area / hull_area
            if not (MIN_SOLIDITY <= solidity <= MAX_SOLIDITY):
                continue
            box = frame_bgr[y:y + h, x:x + w, :3].astype(np.int16)
            cyan = ((box[..., 0] - box[..., 2]) > 35) & ((box[..., 1] - box[..., 2]) > 15)
            cyan_share = float(cyan[inside].mean())
            if cyan_share < MIN_CYAN:
                continue
            enclosed = _enclosed_share(cyan & inside, comp > 0)
            if enclosed < MIN_ENCLOSED_CYAN:
                continue
            contrast = _contrast(mn, white, comp, hull, x, y, w, h)
            if contrast >= MIN_CONTRAST:
                return {"x": x, "y": y, "w": w, "h": h, "cut": cut,
                        "size": round(max(w, h) / win_h, 4),
                        "solidity": round(solidity, 3), "cyan": round(cyan_share, 3),
                        "enclosed": round(enclosed, 2), "contrast": round(contrast, 2)}
    return None


def _enclosed_share(cyan: np.ndarray, blob: np.ndarray) -> float:
    """Share of the ``cyan`` pixels with ``blob`` pixels above, below, left
    and right of them (both masks of the blob's box)."""
    total = int(cyan.sum())
    if total == 0:
        return 0.0
    up = np.maximum.accumulate(blob, axis=0)
    down = np.maximum.accumulate(blob[::-1], axis=0)[::-1]
    left = np.maximum.accumulate(blob, axis=1)
    right = np.maximum.accumulate(blob[:, ::-1], axis=1)[:, ::-1]
    return float((cyan & up & down & left & right).sum()) / total


def _contrast(mn, white, comp, hull, x, y, w, h) -> float:
    """Median white of the blob over the brightest tenth (90th percentile)
    of a ring around its hull, both on the min channel ``mn``."""
    frame_h, frame_w = mn.shape
    m = max(2, int(round(RING_WIDTH * max(w, h))))
    x0, y0 = max(0, x - m), max(0, y - m)
    x1, y1 = min(frame_w, x + w + m), min(frame_h, y + h + m)
    area = np.zeros((y1 - y0, x1 - x0), np.uint8)
    area[y - y0:y - y0 + h, x - x0:x - x0 + w] = hull
    outer = cv2.dilate(area, np.ones((2 * m + 1, 2 * m + 1), np.uint8))
    inner = cv2.dilate(area, np.ones((3, 3), np.uint8))
    ring = mn[y0:y1, x0:x1][(outer > 0) & (inner == 0)]
    blob = mn[y:y + h, x:x + w][(comp > 0) & (white[y:y + h, x:x + w] > 0)]
    if ring.size == 0 or blob.size == 0:
        return 0.0
    return float(np.median(blob)) / max(float(np.percentile(ring, 90)), 1.0)


# --------------------------------------------------------------- appearance
#
# The bubble is drawn in the world, at a height above the character, while
# the name tags under it are drawn a fixed number of pixels above the head:
# the farther the camera, the smaller the bubble and the lower it sits, until
# the name tag lines cover its lower half (measured on the test rig: 29 px
# at the login distance on 800x600, 19 px with the camera wheeled out to the
# game's limit, behind "[GM-TEAM]"). On snow, the gaps between the letters
# are as bright as the bubble and merge with it. Half a bubble under a text
# line fails the shape checks above, so a second cue that a cover does not
# spoil: the bubble APPEARS. Name tags, snow, water and the character stay
# as they were a moment ago; the visible part of the bubble turns from
# whatever was there into bright white with the cyan fish in it.

APPEAR_GAIN = 45          # min-channel brighter than the brightest it was lately ...
# ... or, where that was already light (snow on a bright capture), this share
# of the headroom left up to white, at least APPEAR_GAIN_FLOOR: snow at 212
# and the bubble at 251 (lighter mid-tones) is 39 brighter, which the fixed 45
# missed; so did every snow bite of an over-exposed (HDR desktop) copy.
# Rig recordings 2026-12-01 (snow and water, 4 camera distances, 25 / 12 /
# 6 fps, 9 capture effects): misses 7 -> 0; false bites unchanged except
# over-exposed x1.6 (5 -> 7, the name tag line flashing white), which the
# capture avoids under HDR by reading the window render (screen_capture).
APPEAR_GAIN_SHARE = 0.6
APPEAR_GAIN_FLOOR = 18
APPEAR_WHITE = 170        # ... and at least this white (min channel)
APPEAR_MIN_SIZE = 0.015   # visible part, share of the window height (19 px bubble at 600: 0.032)
APPEAR_MAX_SIZE = 0.12
APPEAR_MIN_AREA = 0.15    # new white pixels / (size^2): a round bubble, half covered by a text line, fills 0.26-0.3, nearly hidden behind one 0.2
APPEAR_MIN_CYAN = 4       # changed cyan pixels next to the new white (the fish)
APPEAR_CHANGED = 30       # a cyan pixel counts when it changed this much (water stays water)
APPEAR_SAMPLE = 0.12      # s between remembered frames
APPEAR_KEEP = 1.5         # s of frames remembered
APPEAR_SKIP = 0.2         # the newest this many s are not part of "lately"
APPEAR_STILL = 0.08       # s it must be seen in the same place: a big snowflake falling
                          # past the name tags (test rig) moves 6-10 px in that time,
                          # the bubble stays where it is (the character does not move)
APPEAR_STILL_PX = 2
APPEAR_SCENE_CUT = 0.25   # share of the strip changed at once: the camera turned (a player
                          # during a pause, a teleport): start remembering again


# Gain needed per level it was lately (see APPEAR_GAIN_SHARE)
_APPEAR_NEED = np.clip(np.arange(255, -1, -1) * APPEAR_GAIN_SHARE, APPEAR_GAIN_FLOOR, APPEAR_GAIN).astype(np.uint8)


class AppearWatch:
    """Watches the bite wait's strip for a bubble that just appeared. Feed
    every polled strip (same size and place each time); returns what was
    found, or None."""

    def __init__(self):
        self._samples = []        # (time, min-channel image)
        self._last_at = float("-inf")
        self._seen = None         # (first time, x, y, w, h) of the candidate being confirmed
        self._shape = None

    def reset(self) -> None:
        self.__init__()

    def feed(self, frame_bgr: np.ndarray, win_w: float, win_h: float, crop_left: float = 0,
             now: Optional[float] = None) -> Optional[dict]:
        import time as _time
        if frame_bgr is None or frame_bgr.ndim != 3 or win_h <= 0:
            return None
        now = _time.perf_counter() if now is None else now
        bgr = np.ascontiguousarray(frame_bgr[..., :3])
        b, g, r = cv2.split(bgr)
        mn = cv2.min(cv2.min(b, g), r)
        if self._shape != mn.shape:
            self.reset()
            self._shape = mn.shape
        old = [s for s in self._samples if now - s[0] >= APPEAR_SKIP]
        if old and cv2.countNonZero(cv2.compare(cv2.absdiff(mn, old[-1][1]), APPEAR_GAIN, cv2.CMP_GT)) \
                > mn.size * APPEAR_SCENE_CUT:
            self.reset()
            self._shape = mn.shape
            old = []
        found = self._look(bgr, mn, old, win_w, win_h, crop_left) if len(old) >= 3 else None
        if now - self._last_at >= APPEAR_SAMPLE:
            self._last_at = now
            self._samples.append((now, mn, bgr))
            self._samples = [s for s in self._samples if now - s[0] <= APPEAR_KEEP]
        if found is None:
            self._seen = None
            return None
        cx, cy = found["x"] + found["w"] / 2, found["y"] + found["h"] / 2
        seen = self._seen
        if seen is None or abs(seen[1] - cx) > APPEAR_STILL_PX or abs(seen[2] - cy) > APPEAR_STILL_PX:
            self._seen = (now, cx, cy)
            return None
        if now - seen[0] < APPEAR_STILL:
            return None
        return dict(found, still=round(now - seen[0], 2))

    def _look(self, bgr, mn, old, win_w, win_h, crop_left) -> Optional[dict]:
        lately = old[0][1].copy()
        for _, m, _ in old[1:]:
            lately = cv2.max(lately, m)
        mx = cv2.max(cv2.max(bgr[..., 0], bgr[..., 1]), bgr[..., 2])
        grayish = cv2.subtract(mx, mn) <= MAX_WHITE_SATURATION
        gain = cv2.subtract(mn, lately)
        need = cv2.LUT(lately, _APPEAR_NEED)
        new_white = ((gain >= need) & (gain > 0) & (mn >= APPEAR_WHITE) & grayish).view(np.uint8)
        if cv2.countNonZero(new_white) < (APPEAR_MIN_SIZE * win_h) ** 2 * APPEAR_MIN_AREA:
            return None
        # a name tag line across the bubble splits what is seen of it in two
        closed = cv2.morphologyEx(new_white, cv2.MORPH_CLOSE, _JOIN)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
        lo, hi = APPEAR_MIN_SIZE * win_h, APPEAR_MAX_SIZE * win_h
        centre = win_w / 2 - crop_left
        ref_bgr = old[-1][2].astype(np.int16)
        for i in range(1, n):
            x, y, w, h, area = (int(v) for v in stats[i])
            big = max(w, h)
            if not lo <= big <= hi or abs(x + w / 2 - centre) > MAX_CENTRE_OFFSET * win_w:
                continue
            area = int(np.count_nonzero(new_white[y:y + h, x:x + w][labels[y:y + h, x:x + w] == i]))
            if area < big * big * APPEAR_MIN_AREA:
                continue
            # the fish: cyan pixels that changed, in the patch or just round it
            m = max(2, big // 6)
            x0, y0 = max(0, x - m), max(0, y - m)
            x1, y1 = min(bgr.shape[1], x + w + m), min(bgr.shape[0], y + h + m)
            box = bgr[y0:y1, x0:x1].astype(np.int16)
            cyan = ((box[..., 0] - box[..., 2]) > 35) & ((box[..., 1] - box[..., 2]) > 15)
            changed = np.abs(box - ref_bgr[y0:y1, x0:x1]).max(axis=2) >= APPEAR_CHANGED
            fish = int(np.count_nonzero(cyan & changed))
            if fish < APPEAR_MIN_CYAN:
                continue
            return {"x": x, "y": y, "w": w, "h": h, "size": round(big / win_h, 4),
                    "fill": round(area / float(big * big), 2), "fish": fish}
        return None


# A shape-check bubble smaller than this (camera far away) must be seen in
# the same place again APPEAR_STILL later: a snowflake of that size passed
# every shape check on washed-out captures (Windows HDR), and it moves.
SMALL_SIZE = 0.04


class StillShape:
    """Confirms small shape-check bubbles by their standing still."""

    def __init__(self):
        self._seen = None          # (time, centre x, centre y)

    def feed(self, found: Optional[dict], now: float) -> Optional[dict]:
        """``found``: find_bite_bubble's result for this poll. Returns it when
        it may count as a bite now."""
        if found is None:
            self._seen = None
            return None
        if found["size"] >= SMALL_SIZE:
            return found
        cx, cy = found["x"] + found["w"] / 2, found["y"] + found["h"] / 2
        seen = self._seen
        if seen is None or abs(seen[1] - cx) > APPEAR_STILL_PX or abs(seen[2] - cy) > APPEAR_STILL_PX:
            self._seen = (now, cx, cy)
            return None
        return found if now - seen[0] >= APPEAR_STILL else None
