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
# Bubble size, as a share of the window height (seen: 0.043-0.05 on two
# servers and resolutions; 0.0465 the smallest in the sweep on windows of
# 600 px and more). Snowflakes on the name tag line are 0.025-0.038.
MIN_SIZE = 0.04
MAX_SIZE = 0.10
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
