"""Where the inventory is inside the game window, and which page it shows.

Both are worked out from the configured inventory page tabs
(``inv_page_N_pos``, window-relative): the item grid sits right below the
tabs, and the tab of the page on screen is drawn differently from the others.

All coordinates are window-relative, in the frame of reference of
``WindowManager.get_window_rect`` (title bar included on Windows, client area
on Linux); the tab positions were captured in that same frame, so nothing here
depends on the platform.
"""

import time
from typing import Callable, Dict, Optional, Tuple

import numpy as np

Point = Tuple[int, int]
Rect = Tuple[int, int, int, int]          # x, y, width, height

GRID_WIDTH = 160        # 5 slots of 32 px
SLOT = 32
GRID_ROWS = 9           # rows of a page (config: inventory_rows)
TOP_MARGIN = 4          # strip starts this far below the lowest tab position
GRID_GAP_MAX = 20       # the grid's top edge lies at most this far below the lowest tab position
SIDE_MARGIN = 8
BOTTOM_MARGIN = 30      # the strip ends this far above the window's bottom
MIN_WIDTH, MIN_HEIGHT = GRID_WIDTH, 64

FALLBACK_WIDTH = 200    # no tabs configured: the right-hand 200 px ...
FALLBACK_TOP = 200      # ... from y=200 down

GRID_COLS = 5
# Display scales a game window can be drawn at: Windows enlarges a game that
# does not handle display scaling by its scale (125 %, 150 %, ...), so a
# slot is 40 or 48 px on screen instead of 32.
UI_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0)
# Grid finder (find_grid). Every slot is drawn with the same frame and
# background, so the picture of a grid repeats itself one slot further and
# not half a slot further (repeat_scores), whatever the skin; the slot
# borders then settle where exactly the slots start (lattice_scores). Both
# on the searched area with its contrast evened out (a dark or a light skin
# scores alike). Measured on 151 pictures (test rig at 1-2x display scale,
# 5 button layouts, 13 reskins, the Akira skin with textured slots, strips
# of 3 other servers, closed inventories): repetition 1.4-80 on real grids
# (a page of 45 identical items 37), at most 1.1 anywhere else; nothing was
# taken for a grid, and the two grids missed scored below 1.4 (the old rule
# then stays).
GRID_MIN_REPEAT = 1.4
GRID_MAX_RIVAL = 0.75   # the best place that is not this grid, as a share of its score
GRID_MIN_BORDER = 1.2   # slot borders at the found place (a repeating texture is no grid)
GRID_MARGIN = 0.375    # slots of margin round a found grid in the strip
GRID_TAB_REACH = 2.5    # slots: a page tab lies at most this far from the grid
GRID_RETRY = 10.0       # s before a grid that was not found is looked for again

TAB_PATCH = 4           # the tab is judged on a 9x9 px patch around its position
TAB_MIN_CONTRAST = 18   # how far the active tab's color must be from the others
TAB_MAX_OTHERS = 0.35   # ... and how close to each other the others must stay


def tab_points(config: dict, win_w: Optional[int] = None, win_h: Optional[int] = None) -> Dict[int, Point]:
    """The configured page tabs, {page number: (x, y)}. Positions that are
    not two numbers, or lie outside the window, are left out."""
    points: Dict[int, Point] = {}
    for page in range(1, 9):
        value = config.get(f"inv_page_{page}_pos")
        try:
            if not value or len(value) != 2:
                continue
            x, y = int(value[0]), int(value[1])
        except (TypeError, ValueError):
            continue
        if x < 0 or y < 0 or (win_w is not None and x >= win_w) or (win_h is not None and y >= win_h):
            continue
        points[page] = (x, y)
    return points


def fixed_strip(win_w: int, win_h: int, width: int = FALLBACK_WIDTH, top: int = FALLBACK_TOP) -> Rect:
    """The strip used when no tab is configured: the right-hand side of the window."""
    return (win_w - width, top, width, win_h - top - BOTTOM_MARGIN)


def strip_rect(config: dict, win_w: int, win_h: int, fallback_width: int = FALLBACK_WIDTH,
               fallback_top: int = FALLBACK_TOP) -> Tuple[Rect, str]:
    """The rectangle to capture for the inventory grid, and where it came
    from ("tabs" or "fixed").

    With tabs configured it starts just below the lowest tab and is as wide
    as the grid can be given where the tabs are: every tab lies above the
    grid, so the grid cannot reach further than its own width from any of
    them; with pages 1-4 all set, the outer tabs are also known to sit in
    the outer half of the grid. It is as tall as the grid (``inventory_rows``
    rows of 32 px, 9 by default) can be: slot-like UI further down must not
    count as free room on the page."""
    points = tab_points(config, win_w, win_h)
    if points:
        xs = [p[0] for p in points.values()]
        ys = [p[1] for p in points.values()]
        left, right = max(xs) - GRID_WIDTH, min(xs) + GRID_WIDTH
        if all(page in points for page in (1, 2, 3, 4)):
            left = max(left, min(xs) - GRID_WIDTH // 2)
            right = min(right, max(xs) + GRID_WIDTH // 2)
        left = max(0, left - SIDE_MARGIN)
        right = min(win_w, right + SIDE_MARGIN)
        top = max(ys) + TOP_MARGIN
        try:
            rows = max(1, int(config.get("inventory_rows", GRID_ROWS)))
        except (TypeError, ValueError):
            rows = GRID_ROWS
        grid_bottom = max(ys) + GRID_GAP_MAX + rows * SLOT + 4
        bottom = min(win_h - BOTTOM_MARGIN, grid_bottom)
        if right - left >= MIN_WIDTH and bottom - top >= MIN_HEIGHT:
            return (left, top, right - left, bottom - top), "tabs"
    return fixed_strip(win_w, win_h, fallback_width, fallback_top), "fixed"


def _rows(config: dict) -> int:
    try:
        return max(1, int(config.get("inventory_rows", GRID_ROWS)))
    except (TypeError, ValueError):
        return GRID_ROWS


def grid_search_rect(points: Dict[int, Point], win_w: int, win_h: int, rows: int = GRID_ROWS,
                     scale: float = max(UI_SCALES)) -> Optional[Rect]:
    """The part of the window the grid can be in, given the page tabs: any
    side of them (servers put the page buttons above the grid, below it, in
    one row, two rows, or split above and below), up to a grid's size away."""
    if not points:
        return None
    xs = [p[0] for p in points.values()]
    ys = [p[1] for p in points.values()]
    reach_x = int((GRID_COLS + GRID_TAB_REACH + 1) * SLOT * scale)
    reach_y = int((rows + GRID_TAB_REACH + 1) * SLOT * scale)
    x1, y1 = max(0, min(xs) - reach_x), max(0, min(ys) - reach_y)
    x2, y2 = min(win_w, max(xs) + reach_x), min(win_h, max(ys) + reach_y)
    if x2 - x1 < GRID_WIDTH or y2 - y1 < SLOT * 2:
        return None
    return (x1, y1, x2 - x1, y2 - y1)


def _line_offsets(pitch: float, n: int):
    return [int(round(k * pitch)) for k in range(n + 1)]


def lattice_scores(gray: np.ndarray, pitch: float, cols: int = GRID_COLS,
                   rows: int = GRID_ROWS) -> Optional[np.ndarray]:
    """For every place (x, y) of a ``cols`` x ``rows`` grid of ``pitch`` px
    slots in ``gray``: how much stronger the edges along its slot borders are
    than the edges through the middle of its slots. Nothing about the slots'
    look counts, only that they are a grid, so any skin of the inventory
    scores alike. A line may lie a pixel off (a fractional pitch rounds)."""
    import cv2
    g = gray.astype(np.float32)
    ex = cv2.dilate(np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)), np.ones((1, 3), np.uint8))
    ey = cv2.dilate(np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)), np.ones((3, 1), np.uint8))
    h, w = g.shape
    xo, yo = _line_offsets(pitch, cols), _line_offsets(pitch, rows)
    gw, gh = xo[-1], yo[-1]
    half = int(round(pitch / 2))
    if w <= gw + half or h <= gh + half:
        return None
    ny, nx = h - gh, w - gw
    col_sum = np.vstack([np.zeros((1, w), np.float32), np.cumsum(ex, axis=0)])
    row_sum = np.hstack([np.zeros((h, 1), np.float32), np.cumsum(ey, axis=1)])
    vseg = col_sum[gh:gh + ny, :] - col_sum[:ny, :]     # ex summed down a grid-tall run from each y
    hseg = row_sum[:, gw:gw + nx] - row_sum[:, :nx]     # ey summed along a grid-wide run from each x
    on = np.zeros((ny, nx), np.float32)
    off = np.zeros((ny, nx), np.float32)
    for k, o in enumerate(xo):
        on += vseg[:, o:o + nx]
        if k < cols:
            off += vseg[:, o + half:o + half + nx]
    for k, o in enumerate(yo):
        on += hseg[o:o + ny, :]
        if k < rows:
            off += hseg[o + half:o + half + ny, :]
    n_on = (cols + 1) * gh + (rows + 1) * gw
    n_off = cols * gh + rows * gw
    # +4: a flat area (no edges at all) is not a grid
    return (on / n_on) / (off / n_off + 4.0)


def repeat_scores(gray: np.ndarray, pitch: int, cols: int = GRID_COLS, rows: int = GRID_ROWS,
                  eps: float = 3.0) -> Optional[np.ndarray]:
    """For every place of a ``cols`` x ``rows`` grid of ``pitch`` px slots:
    how much better the picture repeats itself one slot further (right and
    down) than half a slot further. Every slot is drawn with the same frame
    and background, whatever the skin (plain, textured, rounded), so a grid
    repeats at its pitch; the world and other windows do not. Items make
    their slots differ from the next, so a page full of different items
    repeats less (lattice_scores still sees its borders)."""
    import cv2
    g = gray.astype(np.float32)
    h, w = g.shape
    gw, gh = cols * pitch, rows * pitch
    half = pitch // 2
    if w <= gw or h <= gh or half < 1:
        return None

    def box(img, bw, bh):
        ii = cv2.integral(img, sdepth=cv2.CV_64F)
        return (ii[bh:, bw:] - ii[:-bh, bw:] - ii[bh:, :-bw] + ii[:-bh, :-bw])[:h - gh, :w - gw]

    def shifted(d):
        dx = box(np.abs(g[:, d:] - g[:, :-d]), gw - d, gh) / ((gw - d) * gh)
        dy = box(np.abs(g[d:, :] - g[:-d, :]), gw, gh - d) / (gw * (gh - d))
        return dx + dy

    return ((shifted(half) + eps) / (shifted(pitch) + eps)).astype(np.float32)


class GridFind:
    """The inventory grid found in a picture (window coordinates)."""

    def __init__(self, x: int, y: int, pitch: float, rows: int, score: float, second: float):
        self.x, self.y, self.pitch, self.rows = x, y, pitch, rows
        self.score, self.second = score, second

    @property
    def scale(self) -> float:
        return self.pitch / SLOT

    @property
    def rect(self) -> Rect:
        return (self.x, self.y, int(round(GRID_COLS * self.pitch)), int(round(self.rows * self.pitch)))

    def __repr__(self):
        return (f"GridFind(rect={self.rect}, pitch={self.pitch:g}, score={self.score:.2f}, "
                f"second={self.second:.2f})")


def _normalized(gray: np.ndarray) -> np.ndarray:
    """``gray`` with its contrast evened out: mean 128, standard deviation 40."""
    g = gray.astype(np.float32)
    return np.clip((g - float(g.mean())) / max(float(g.std()), 8.0) * 40.0 + 128.0, 0, 255)


def _settle_extent(g: np.ndarray, x: int, y: int, pitch: int, rows: int, extra: int = 1) -> Tuple[int, int]:
    """Moves a found grid by whole slots so that it covers the rows and
    columns that look most like slots (``x``, ``y`` in ``g``). Repetition
    alone prefers rows without items (a row of fresh, glowing catches
    repeats worst) and a whole-slot shift shares all but one row. A slot row
    has every inner slot border (the 4 lines between its 5 slots) all the
    way down it, items or not; the page buttons, the equipment or the gold
    line next to the grid miss some of them. So a row counts by its weakest
    inner border, a column likewise."""
    import cv2
    ex = cv2.dilate(np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)), np.ones((1, 3), np.uint8))
    ey = cv2.dilate(np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)), np.ones((3, 1), np.uint8))
    h, w = g.shape

    def weakest(energy, start, lines, vertical):
        if start < 0 or start + pitch > (h if vertical else w):
            return -1.0
        vals = []
        for o in lines:
            if not 0 <= o < (w if vertical else h):
                return -1.0
            seg = energy[start:start + pitch, o] if vertical else energy[o, start:start + pitch]
            vals.append(float(seg.mean()))
        return min(vals)

    def best_shift(scores_of):
        options = [(sum(scores_of(k)), -abs(k), k) for k in range(-extra, extra + 1)]
        options = [o for o in options if o[0] >= 0]
        return max(options)[2] if options else 0

    inner_x = [x + k * pitch for k in range(1, GRID_COLS)]
    row_sc = {k: weakest(ex, y + k * pitch, inner_x, True) for k in range(-extra, rows + extra)}
    dy = best_shift(lambda k: [row_sc[r] if row_sc[r] >= 0 else -1e9 for r in range(k, k + rows)])
    y += dy * pitch
    inner_y = [y + k * pitch for k in range(1, rows)]
    col_sc = {k: weakest(ey, x + k * pitch, inner_y, False) for k in range(-extra, GRID_COLS + extra)}
    dx = best_shift(lambda k: [col_sc[c] if col_sc[c] >= 0 else -1e9 for c in range(k, k + GRID_COLS)])
    return x + dx * pitch, y


def _phase_from_slots(x: int, y: int, pitch: int, rows: int, centers) -> Tuple[int, int]:
    """Shifts the grid at (x, y) by less than half a slot so that the slot
    centres in or next to it sit in the middle of its slots. Only when at
    least 2 of them agree (within 3 px) on the shift."""
    half = pitch / 2.0
    w, h = GRID_COLS * pitch, rows * pitch
    shifts = []
    for cx, cy in centers:
        if not (x - half <= cx <= x + w + half and y - half <= cy <= y + h + half):
            continue
        sx = ((cx - x - half + half) % pitch) - half       # off the nearest slot middle, in (-half, half]
        sy = ((cy - y - half + half) % pitch) - half
        shifts.append((sx, sy))
    if len(shifts) < 2:
        return x, y
    mx = float(np.median([s[0] for s in shifts]))
    my = float(np.median([s[1] for s in shifts]))
    agree = sum(1 for sx, sy in shifts if abs(sx - mx) <= 3 and abs(sy - my) <= 3)
    if agree < 2 or agree < len(shifts) * 0.6:
        return x, y
    return int(round(x + mx)), int(round(y + my))


def find_grid(frame: Optional[np.ndarray], origin: Point = (0, 0), points: Optional[Dict[int, Point]] = None,
              rows: int = GRID_ROWS, scales=UI_SCALES, report: Optional[dict] = None,
              slot_centers: Optional[list] = None) -> Optional[GridFind]:
    """The inventory grid (5 columns, ``rows`` rows of square slots) in
    ``frame``, a capture whose corner is ``origin`` in the window, at one of
    ``scales`` (slot pitch 32 px x scale). With ``points`` (the page tabs) the
    grid must lie next to one of them. None when nothing repeats like a grid
    (GRID_MIN_REPEAT), when another place does nearly as well
    (GRID_MAX_RIVAL), or when the place has no slot borders.
    ``slot_centers``: centres of slots found by their picture in ``frame``
    (empty slots): where some lie in the grid, they say to the pixel where
    its slots start (a blurred capture can put the borders' strongest edge
    a third of a slot off)."""
    if frame is None or frame.ndim < 2 or frame.size == 0:
        return None
    import cv2
    gray = frame if frame.ndim == 2 else cv2.cvtColor(np.ascontiguousarray(frame[:, :, :3]), cv2.COLOR_BGR2GRAY)
    g = _normalized(gray)
    found = []   # (repeat score, best elsewhere at this pitch, x, y, pitch) per scale
    for scale in scales:
        pitch = int(round(SLOT * scale))
        scores = repeat_scores(g, pitch, GRID_COLS, rows)
        if scores is None:
            continue
        if points:
            # Only places next to a tab: the tabs belong to this grid
            gw, gh = GRID_COLS * pitch, rows * pitch
            reach = GRID_TAB_REACH * pitch
            ys, xs = np.mgrid[0:scores.shape[0], 0:scores.shape[1]]
            gx, gy = xs + origin[0], ys + origin[1]
            near = np.zeros(scores.shape, bool)
            for px, py in points.values():
                dx = np.maximum(np.maximum(gx - px, 0), px - (gx + gw))
                dy = np.maximum(np.maximum(gy - py, 0), py - (gy + gh))
                near |= np.maximum(dx, dy) <= reach
            scores = np.where(near, scores, 0.0)
        y, x = np.unravel_index(int(scores.argmax()), scores.shape)
        top = float(scores[y, x])
        # The best place that is not this grid: the same grid shifted by
        # whole slots (one more row below it) or by a few pixels is still
        # it. What is left is another grid elsewhere (a storage window).
        masked = scores.copy()
        rx, ry = int(round((GRID_COLS + 0.5) * pitch)), int(round((rows + 0.5) * pitch))
        masked[max(0, y - ry):y + ry + 1, max(0, x - rx):x + rx + 1] = 0.0
        found.append((top, float(masked.max()), int(x), int(y), pitch))
    if not found:
        return None
    best = max(found, key=lambda f: f[0])
    top, elsewhere, x, y, pitch = best
    # Every other scale's best is a rival too: the grid must clearly be a
    # grid of this pitch.
    second = max([elsewhere] + [f[0] for f in found if f is not best])
    # A picture that repeats every slot repeats from anywhere within the
    # grid: the slot borders settle where the slots start (within half a slot)
    border = 0.0
    lines = lattice_scores(g, float(pitch), GRID_COLS, rows)
    if lines is not None:
        half = pitch // 2
        y0, x0 = max(0, y - half), max(0, x - half)
        near_lines = lines[y0:y + half + 1, x0:x + half + 1]
        if near_lines.size:
            yy, xx = np.unravel_index(int(near_lines.argmax()), near_lines.shape)
            y, x, border = y0 + int(yy), x0 + int(xx), float(near_lines[yy, xx])
    if slot_centers:
        x, y = _phase_from_slots(x, y, pitch, rows, slot_centers)
    if border > 0:
        x, y = _settle_extent(g, x, y, pitch, rows)
    find = GridFind(x + origin[0], y + origin[1], pitch, rows, top, second)
    if report is not None:
        report["scales"] = [(round(f[4] / SLOT, 2), round(f[0], 2), round(f[1], 2), (f[2] + origin[0], f[3] + origin[1]))
                            for f in found]
        report["best"] = find
        report["border"] = round(border, 2)
    if top < GRID_MIN_REPEAT or second > GRID_MAX_RIVAL * top or border < GRID_MIN_BORDER:
        return None
    return find


def strip_from_grid(grid: GridFind, win_w: int, win_h: int) -> Rect:
    """The capture rectangle round a found grid: the grid plus a margin, so a
    slot at its edge is whole and the empty-slot match has room."""
    x, y, w, h = grid.rect
    # The found corner can be off by a few pixels (on a page full of items
    # up to 9 px): a margin of 3/8 of a slot keeps every slot whole.
    m = int(round(max(SIDE_MARGIN, GRID_MARGIN * grid.pitch)))
    x1, y1 = max(0, x - m), max(0, y - TOP_MARGIN - m)
    x2, y2 = min(win_w, x + w + m), min(win_h, y + h + m)
    return (x1, y1, x2 - x1, y2 - y1)


class GridLocator:
    """Finds the inventory grid in the game window once per window size and
    page-tab layout and keeps it (strip_rect's rule is the fallback, and what
    is used without tabs). ``grab(x, y, w, h)`` is a window-relative capture."""

    def __init__(self, retry: float = GRID_RETRY):
        self.retry = retry
        self.grid: Optional[GridFind] = None
        self._key = None
        self._next_try = 0.0
        self.last_detail = ""

    def forget(self) -> None:
        """Look again at the next call (the inventory may have been moved)."""
        self._key = None
        self.grid = None
        self._next_try = 0.0

    def strip(self, config: dict, win_w: int, win_h: int, grab: Optional[Callable],
              fallback_width: int = FALLBACK_WIDTH, fallback_top: int = FALLBACK_TOP,
              slot_finder: Optional[Callable] = None) -> Tuple[Rect, str]:
        """``slot_finder(frame)``: centres of empty slots found by their
        picture in a 1:1 capture (they settle where the slots start)."""
        rect, source = strip_rect(config, win_w, win_h, fallback_width, fallback_top)
        points = tab_points(config, win_w, win_h)
        if grab is None or not points or not config.get("inventory_grid_search", True):
            return rect, source
        rows = _rows(config)
        key = (win_w, win_h, tuple(sorted(points.items())), rows)
        now = time.monotonic()
        if key != self._key or (self.grid is None and now >= self._next_try):
            self._key = key
            self.grid = None
            area = grid_search_rect(points, win_w, win_h, rows)
            frame = None
            if area is not None:
                try:
                    frame = grab(*area)
                except Exception:
                    frame = None
            if frame is not None:
                centers = None
                if slot_finder is not None:
                    try:
                        centers = [(cx + area[0], cy + area[1]) for cx, cy in slot_finder(frame)]
                    except Exception:
                        centers = None
                self.grid = find_grid(frame, area[:2], points, rows, slot_centers=centers)
            self.last_detail = (f"grid {self.grid} in {area}" if self.grid else
                                f"no grid found in {area} ({'no picture' if frame is None else 'no clear grid'})")
            if self.grid is None:
                self._next_try = now + self.retry
        if self.grid is not None:
            return strip_from_grid(self.grid, win_w, win_h), "grid"
        return rect, source


def tabs_rect(points: Dict[int, Point], win_w: int, win_h: int) -> Optional[Rect]:
    """The small rectangle that holds every tab's patch (None without tabs)."""
    if not points:
        return None
    xs = [p[0] for p in points.values()]
    ys = [p[1] for p in points.values()]
    x1, y1 = max(0, min(xs) - TAB_PATCH), max(0, min(ys) - TAB_PATCH)
    x2, y2 = min(win_w, max(xs) + TAB_PATCH + 1), min(win_h, max(ys) + TAB_PATCH + 1)
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2 - x1, y2 - y1)


def active_tab(frame: np.ndarray, origin: Point, points: Dict[int, Point]) -> Tuple[Optional[int], str]:
    """Which tab is drawn as the active one in ``frame`` (a capture whose
    top-left corner is ``origin`` in the window).

    The active tab is the one whose color stands out while all the others
    look alike. Each tab is reduced to the median color of a small patch, so
    the label under the click position does not count. Returns (page number
    or None, what was measured). None when no tab stands out, or more than
    one does (a tab under the cursor is drawn brighter too, and on a slow
    machine the old page's tab is still lit for a moment)."""
    if len(points) < 3:
        return None, "fewer than 3 tabs configured"
    if frame is None or frame.ndim != 3:
        return None, "no frame"
    pages = sorted(points)
    colors = []
    for page in pages:
        x, y = points[page][0] - origin[0], points[page][1] - origin[1]
        patch = frame[max(0, y - TAB_PATCH):y + TAB_PATCH + 1, max(0, x - TAB_PATCH):x + TAB_PATCH + 1]
        if patch.size == 0:
            return None, f"tab {page} is outside the capture"
        colors.append(np.median(patch.reshape(-1, patch.shape[2]), axis=0))
    colors = np.array(colors, dtype=np.float32)
    distance = np.abs(colors - np.median(colors, axis=0)).max(axis=1)
    order = np.argsort(distance)[::-1]
    top, second = float(distance[order[0]]), float(distance[order[1]])
    measured = "tab contrast " + " ".join(f"{p}:{d:.0f}" for p, d in zip(pages, distance))
    if top < TAB_MIN_CONTRAST:
        return None, measured + " (no tab stands out)"
    if second > TAB_MAX_OTHERS * top:
        return None, measured + " (more than one tab stands out)"
    return pages[int(order[0])], measured


SLOT_MATCH_TOL = 6     # px two empty-slot positions may differ and still be the same slot


def same_empty_slots(before, after, allowed: int = 1) -> Tuple[bool, int]:
    """Whether two empty-slot scans of the inventory strip look like the
    same page: after a tab click, the page did not switch. Returns (same,
    number of slots found in only one of them).

    Empty slots, not pixels: the strip's left part can show the game world
    behind the inventory, where characters move. ``allowed`` slots may
    differ, for an item landing during the switch. Two different pages with
    nearly the same free slots read as "same"; the caller then clicks the
    tab once more, which does nothing when its page is already showing."""
    before, after = list(before or []), list(after or [])
    unmatched = list(after)
    differ = 0
    for bx, by in before:
        hit = next((i for i, (ax, ay) in enumerate(unmatched)
                    if abs(ax - bx) <= SLOT_MATCH_TOL and abs(ay - by) <= SLOT_MATCH_TOL), None)
        if hit is None:
            differ += 1
        else:
            unmatched.pop(hit)
    differ += len(unmatched)
    return differ <= allowed, differ


def wait_for_tab(grab: Callable[[int, int, int, int], Optional[np.ndarray]], points: Dict[int, Point],
                 win_w: int, win_h: int, target: int, keep_going: Callable[[], bool],
                 timeout: float = 2.0, poll: float = 0.05,
                 at_half: Optional[Callable[[], None]] = None) -> Tuple[bool, float, Optional[int], str, int]:
    """Polls the tabs until ``target`` is the active one.

    ``grab`` captures a window-relative rectangle; ``at_half`` is called once
    when half the timeout has passed without the tab becoming active.
    Returns (confirmed, seconds waited, tab last seen active, last
    measurement, number of looks)."""
    rect = tabs_rect(points, win_w, win_h)
    start = time.perf_counter()
    if rect is None or target not in points:
        return False, 0.0, None, "tab not configured", 0
    active, detail, looks, half_done = None, "", 0, at_half is None
    while keep_going():
        frame = grab(*rect)
        looks += 1
        active, detail = active_tab(frame, rect[:2], points) if frame is not None else (None, "capture failed")
        waited = time.perf_counter() - start
        if active == target:
            return True, waited, active, detail, looks
        if waited >= timeout:
            break
        if not half_done and waited >= timeout / 2:
            half_done = True
            at_half()
        time.sleep(poll)
    return False, time.perf_counter() - start, active, detail, looks


def page_on_screen(config: dict, window_manager, capture_mode: str = "auto") -> Tuple[Optional[int], str]:
    """Which configured page the game window shows right now, read from its
    tabs (None when there are fewer than 3 tabs or none stands out). Used
    when a position inside a page is captured, such as the spare armor."""
    _, _, win_w, win_h = window_manager.get_window_rect()
    points = tab_points(config, win_w, win_h)
    rect = tabs_rect(points, win_w, win_h)
    if len(points) < 3 or rect is None:
        return None, f"{len(points)} page tabs configured (3 are needed to read the page)"
    from screen_capture import WindowCapture   # not needed by the pure helpers above
    capture = WindowCapture(window_manager, capture_mode)
    try:
        frame = capture.grab(*rect)
    finally:
        capture.close()
    if frame is None:
        return None, "the tabs could not be captured"
    return active_tab(frame, rect[:2], points)
