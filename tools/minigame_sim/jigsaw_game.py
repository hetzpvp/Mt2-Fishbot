"""A simulated jigsaw event window.

One board, two crate slots, an inventory strip with page tabs, the open /
discard / result dialogs and a piece that follows the cursor. It is drawn
from the bot's own detection templates (assets/jigsaw), so what the detector
sees is what it is tuned for.

Hard-mode options: ``dialog_delay`` / ``piece_delay`` may be (min, max) ranges
(a different delay every time), ``lose_clicks`` drops placement clicks,
``lose_confirms`` drops clicks on a dialog's confirm button, ``lose_slot_clicks``
drops that many clicks that would put a carried crate into its slot,
``discard_delay`` keeps a discarded piece on the cursor until the "server"
answers, ``place_dialog`` asks "Place the piece here?" before a placement, and the window can sit anywhere on the desktop (``left``, ``top``).
``puzzle_at=(x, y)`` draws the real Fish Puzzle window (its textures, 1:1,
the game's layout) with its corner there instead of the plain board: the
bot then has to find it by itself (no grid is defined).
As on a real client, a left click beside the board with a piece held asks
"Discard this piece?" (``stray_discard_dialogs``). ``stray_discard_on_board``
(the numbers of board clicks with a piece held, from 1) makes those clicks ask
it too, as a stuttering client did with a click on the board (chaos round 9).
With ``dialog_text`` the jigsaw's questions have a No (like an invite's):
it closes the question and the piece stays held (``no_answers``).
``stale_dialog`` (s) keeps an answered question drawn that long after it
closed, as a stuttering client did (its frames lag the game's state).
``hide_on_discard`` stops drawing the held piece while "Discard this piece?"
is open, as a real client does.
``lose_crate_clicks`` drops that share of crate clicks (a real client lost
some right after a focus switch: no "Open this box?" came). ``confirm_flicker``
is the world behind the Confirm button moving: every ``flicker_period``
seconds its gray goes up by that much and back (a real character's idle
animation there changed the watched patch by up to 15). ``stray_color``
draws a small patch of no piece's color under an empty cursor.
``crate_tooltip`` draws a crate's tooltip over everything (the dialogs'
message line included) while the cursor is on a filled crate slot.
``lose_result_clicks`` drops that many clicks on the result dialog's OK. ``world_clicks``
counts left clicks that hit nothing but the world (on a real client the
character walks there).

Used headless by tests/test_jigsaw_sim.py (several windows on one simulated
desktop) and live by the simulator window (python tools/minigame_sim)."""

import os
import random
import sys
import time

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

from jigsaw_solver.jigsaw import FIGURES  # noqa: E402

ASSETS = os.path.join(ROOT, "assets", "jigsaw")
W, H = 800, 600
GRID = (100, 150, 264, 176)
CELL = 44
CONFIRM = (400, 380)
NO_BUTTON = (CONFIRM[0] + 70, CONFIRM[1])    # a question dialog's No (an invite's too)
# The real slot layout (measured on two clients) scaled to this board, which
# is the detector's default: 0.193 grid widths right of the grid, 0.168 grid
# heights above and 0.234 below its middle.
SLOTS = {"special": (GRID[0] + GRID[2] + round(GRID[2] * 0.193), GRID[1] + GRID[3] // 2 - round(GRID[3] * 0.168)),
         "normal": (GRID[0] + GRID[2] + round(GRID[2] * 0.193), GRID[1] + GRID[3] // 2 + round(GRID[3] * 0.234))}
PAGES = {1: (640, 180), 2: (680, 180), 3: (720, 180), 4: (760, 180)}
INV_ORIGIN = (W - 200, 200)                              # the bot's inventory strip
FREE_SLOT = (INV_ORIGIN[0] + 150, INV_ORIGIN[1] + 230)   # the empty slot of a page that has room
# The real puzzle window (tools/mt2_assets.py puzzle): grid and slots in it
REAL_ASSETS = os.path.join(ROOT, "tools", "minigame_sim", "assets", "real_mt2")
PUZZLE_GRID_IN_WINDOW = (18, 34)
PUZZLE_CELL = 32
PUZZLE_SLOTS_IN_WINDOW = {"special": (248, 77), "normal": (248, 128)}
# Per figure, one cell of its sprite in the puzzle atlas (x, y)
PUZZLE_CELL_SPRITES = {0: (0, 235), 1: (0, 139), 2: (192, 139), 3: (128, 139), 4: (32, 203), 5: (96, 203), 6: (32, 139)}
FIGURE_FILES = ["Jigsaw_piece6.png", "Jigsaw_piece4.png", "Jigsaw_piece1.png",
                "Jigsaw_piece2.png", "Jigsaw_piece3.png", "Jigsaw_piece5.png"]


def _load(name, flags=cv2.IMREAD_UNCHANGED):
    img = cv2.imread(os.path.join(ASSETS, name), flags)
    assert img is not None, name
    return img


SPECIAL = 6            # the piece a special crate always gives: 3 columns x 2 rows
# Where a real client holds each figure, in cells from its top-left corner
# (measured; see JigsawBot._HOTSPOTS). The special piece is not measured.
HOTSPOTS = {0: (0.5, 0.5), 1: (0.5, 1.5), 2: (0.5, 0.5), 3: (0.5, 0.5), 4: (0.5, 0.5), 5: (1.25, 0.5)}
# How a client turns a click into the piece's top-left cell: the cell under
# the cursor minus a grip (cols, rows), then the piece's box is pushed back
# inside the board (every client source read does that: the stock grid
# picker, globalmetin's fish picker, the test rig's client). The grip differs
# between servers. Reference (official, globalmetin, Akira): the line of 3 is
# gripped by its middle row, 3-wide pieces by their middle column. Some
# servers grip every piece by its top-left cell (player video 2026-12-04:
# the line aimed at rows 0-2 landed on rows 1-3, every time).
REFERENCE_GRIPS = {1: (0, 1), 5: (1, 0), SPECIAL: (1, 0)}
TOP_LEFT_GRIPS = {}
SPECIAL_FILE = "Jigsaw_piece_deluxe.png"


def figure_cells(index):
    """(col, row) offsets of a figure, read from its bitmask."""
    if index == SPECIAL:
        return [(c, r) for c in range(3) for r in range(2)]
    mask = int(FIGURES[index].value)
    return [(a >> 2, a & 3) for a in range(24) if mask & ((1 << 23) >> a)]


class JigsawGame:
    def __init__(self, left=0, seed=1, normal=10 ** 6, special=0, inventory=None,
                 lose_clicks=0.0, dialog_delay=0.0, piece_delay=0.02, pieces=None,
                 gives_pieces=True, top=0, lose_confirms=0.0, lose_slot_clicks=0, shows_result=True,
                 dialog_shade=190, full_pages=(), discard_delay=0.0, place_dialog=False,
                 result_button=(W // 2, int(H * 0.63)), result_delay=0.05, puzzle_at=None,
                 lose_crate_clicks=0.0, confirm_flicker=0, flicker_period=0.12, stray_color=False,
                 lose_result_clicks=0, dialog_text=False, invites=None, reask=False, grips=None,
                 refuse_places=0, answer_delay=0.0, clears_at_result=False, place_delay=0.0,
                 stray_discard_on_board=(), hide_on_discard=False, stale_dialog=0.0, decoy_at_result=None,
                 scene_change_after=None, scene_change_area=None, pressed_after_lost=False,
                 hover_lit=0, crate_tooltip=False):
        self.left, self.top = left, top
        # (x, y, seconds): when a board completes, some other panel with a
        # button shows at (x, y) for that long, from before the result does
        # (release tests 2026-12-06: the bot clicked such a button, beside
        # the result dialog, and left the result open)
        self.decoy_at_result = decoy_at_result
        # after that many placements the whole world behind the windows
        # changes for good (the camera turned or zoomed: real-client release
        # tests 2026-12-06), the area behind Confirm included
        self.scene_change_after = scene_change_after
        self.scene_changed = False
        self.scene_change_area = scene_change_area   # (x, y, w, h): only there (the character), else everywhere
        # a lost OK click leaves the result's button drawn pressed (lighter)
        self.pressed_after_lost = pressed_after_lost
        # the result's OK drawn this much brighter while the cursor is on it
        # (a real client lights its buttons on hover)
        self.hover_lit = hover_lit
        # a filled crate slot under the cursor shows the crate's tooltip,
        # drawn over everything, dialogs included, down over the dialog's
        # message line (a real client at 800x600: diag 20261213_151033)
        self.crate_tooltip = crate_tooltip
        self.result_pressed = False
        self.decoy_until = 0.0
        self.decoy_clicks = 0
        self.stray_discard_on_board = set(stray_discard_on_board)
        self.board_clicks = 0              # left clicks on the board with a piece held
        self.hide_on_discard = hide_on_discard
        self.no_answers = 0                # the jigsaw's questions answered No
        self.stale_dialog = stale_dialog
        self.stale_until = 0.0             # an answered question is still drawn until then
        self.stale_kind = None
        # Grip per figure, (cols, rows) from the top-left cell; missing = (0, 0).
        self.grips = REFERENCE_GRIPS if grips is None else grips
        self.refused = []                  # board clicks the game took as "does not fit"
        # The server refuses the next ``refuse_places`` confirmed placements
        # ("busy"): the piece comes back on the cursor ``answer_delay`` s
        # later (a client that handles the server's answers late).
        self.refuse_places = refuse_places
        self.answer_delay = answer_delay
        self.server_refusals = 0
        self.puzzle_at = puzzle_at
        if puzzle_at is None:
            self.grid, self.cell, self.slot_pos = GRID, CELL, SLOTS
        else:
            px, py = puzzle_at
            self.grid = (px + PUZZLE_GRID_IN_WINDOW[0], py + PUZZLE_GRID_IN_WINDOW[1], 6 * PUZZLE_CELL, 4 * PUZZLE_CELL)
            self.cell = PUZZLE_CELL
            self.slot_pos = {k: (px + x, py + y) for k, (x, y) in PUZZLE_SLOTS_IN_WINDOW.items()}
        self.rng = random.Random(seed)
        self.board = set()                 # (col, row)
        self.cell_figure = {}
        self.slots = {"normal": normal, "special": special}
        # page -> [(section, (x, y) in the strip, stack), ...]; one stack per
        # page may be given without the list.
        self.inventory = {page: (list(items) if isinstance(items, list) else [items])
                          for page, items in (inventory or {}).items()}
        self.page = 1
        # Pages with no empty slot (the bot checks for room before a board)
        self.full_pages = set(full_pages)
        self.carrying = None
        self.cursor = (10, 10)
        self.held = None
        self.held_at = 0.0
        self.stray_color = stray_color
        self.lose_result_clicks = lose_result_clicks
        self.lost_result_clicks = 0
        # A confirmed discard takes the piece off the cursor only when the
        # server answers, this many seconds later (a real client: > 150 ms).
        self.discard_delay = discard_delay
        self.discard_at = None
        # Some servers ask "Place the piece here?" after a click on the board
        # and place the piece only on its Yes.
        self.place_dialog = place_dialog
        self.pending_place = None
        self.dialog = None                 # "open" | "discard" | "result"
        # A slow PC stutters: for ``hitch`` seconds after a board click the
        # window keeps showing the frame of that moment (the held piece still
        # drawn over the board under the cursor). Chaos run 2026-12-05.
        self.hitch = 0.0
        self.frozen_until = 0.0
        self.frozen_frame = None
        self.dialog_at = 0.0
        self.dialog_delay = dialog_delay
        self.piece_delay = piece_delay
        self.lose_clicks = lose_clicks
        self.lose_confirms = lose_confirms
        self.lose_slot_clicks = lose_slot_clicks
        self.lose_crate_clicks = lose_crate_clicks
        self.lost_crate_clicks = 0
        self.confirm_flicker = confirm_flicker
        self.flicker_period = flicker_period
        self.world_clicks = 0              # left clicks on nothing but the world
        self.lost_confirms = 0
        self.lost_slot_clicks = 0
        self.pieces = list(pieces or [])
        self.gives_pieces = gives_pieces
        self.shows_result = shows_result   # False: a full board brings up no result dialog
        self.result_button = result_button # the result dialog's OK (a real client: middle, 52.5 % down)
        self.result_delay = result_delay   # seconds from the last piece to the result dialog
        # True: the board is emptied when it is finished, before its result
        # is answered (the rig client: an empty board under "Puzzle complete!")
        self.clears_at_result = clears_at_result
        # Seconds from a place Yes to the piece on the board (a client that
        # handles the server's answers late); the cursor is empty meanwhile.
        self.place_delay = place_delay
        self.place_at = None               # (time, target) of a placement not drawn yet
        self.crate_clicks_while_placing = 0
        self.result_shown_at = None
        self.result_answered_after = []    # seconds each result dialog waited for its OK
        # Gray of the dialog's Confirm button. The default stands out far more than
        # a real client's (whose button changes the watched patch by 29-47 levels):
        # about 75 on this ~32 background is the real contrast.
        self.dialog_shade = dialog_shade
        # outcome counters
        self.opened = 0
        self.opened_by = {"normal": 0, "special": 0}
        self.opening = "normal"            # kind of the crate being opened
        self.special_opened_on = []        # filled cells when each special crate was opened
        self.special_placed = 0
        self.refills = 0                   # stacks taken out of the inventory
        self.put_back = 0                  # stacks put back into the inventory
        self.placed = 0
        self.discarded = 0
        self.completed = 0
        self.lost = 0
        self.errors = []
        self.page_clicks = 0
        self.early_confirms = 0            # confirm clicked before its dialog was up
        self.stray_discard_dialogs = 0     # "Discard this piece?" asked by a left click beside the board
        # Dialogs with their message line in white, like a real client's
        # (the bot tells its own dialogs from others by it)
        self.dialog_text = dialog_text
        # Like the real client: the question dialog does not block the
        # window, and a crate clicked while "Open this box?" is open (or
        # still coming) closes it and asks again, late again
        self.reask = reask
        self.reasked = 0
        # Someone else's question dialog (a party / guild invite) in the
        # same place and with the same Yes as the jigsaw's, drawn over
        # everything: (first, every, ttl) seconds, ttl None = until answered.
        self.invites = invites
        self.invite = None                 # (text, until) while one is open
        self.invite_next = None if invites is None else time.perf_counter() + invites[0]
        self.invites_shown = 0
        self.invites_accepted = 0          # its Yes clicked after a frame showed it: a wrong action
        self.invite_clicks = 0             # any click on a shown invite (its Yes, No or between): never wanted
        # Yes clicked on an invite no frame had shown yet (it came between the
        # bot's last look and the press): no screen reader can avoid that
        self.invites_unseen_clicks = 0
        self.invite_shown = False
        self.invites_declined = 0          # its No clicked: harmless

        rng = np.random.default_rng(seed)
        # Dark, low-contrast window background (same value on all channels)
        gray = cv2.GaussianBlur(rng.integers(20, 44, size=(H, W), dtype=np.uint8), (15, 15), 0)
        self.background = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
        self.grid_img = cv2.resize(_load("jigsaw_empty_grid.png", cv2.IMREAD_COLOR), GRID[2:])
        self.crate_img = {s: _load(f"jigsaw_{s}_crate.png", cv2.IMREAD_COLOR) for s in ("normal", "special")}
        self.piece_img = [_load(f) for f in FIGURE_FILES] + [_load(SPECIAL_FILE)]
        self.empty_slot_img = cv2.imread(os.path.join(ROOT, "assets", "fishing", "empty_slot.jpg"),
                                         cv2.IMREAD_COLOR)
        if puzzle_at is not None:
            self.puzzle_window = cv2.imread(os.path.join(REAL_ASSETS, "puzzle_window.png"), cv2.IMREAD_COLOR)
            atlas = cv2.imread(os.path.join(REAL_ASSETS, "puzzle_atlas.png"), cv2.IMREAD_UNCHANGED)
            assert self.puzzle_window is not None and atlas is not None, "run tools/mt2_assets.py puzzle"
            self.cell_sprites = {f: atlas[y:y + PUZZLE_CELL, x:x + PUZZLE_CELL]
                                 for f, (x, y) in PUZZLE_CELL_SPRITES.items()}
            self.slot_crate_img = {s: cv2.resize(img, (32, 32), interpolation=cv2.INTER_AREA)
                                   for s, img in self.crate_img.items()}

    # ------------------------------------------------------------------ state

    def mask(self):
        m = 0
        for col, row in self.board:
            m |= (1 << 23) >> (col * 4 + row)
        return m

    def _delay(self, value):
        """A fixed delay, or a new one from a (min, max) range every time."""
        if isinstance(value, (tuple, list)):
            return self.rng.uniform(*value)
        return value

    def _invite_up(self):
        now = time.perf_counter()
        if self.invite is not None and self.invite[1] is not None and now >= self.invite[1]:
            self.invite = None             # expired
        if self.invite is None and self.invite_next is not None and now >= self.invite_next:
            first, every, ttl = self.invites
            name = self.rng.choice(["Kaelthar", "Lyria", "MoonBlade"])
            self.invite = (f"{name} invites you to a party.", None if ttl is None else now + ttl)
            self.invite_shown = False
            self.invites_shown += 1
            self.invite_next = now + every
        return self.invite is not None

    _TEXTS = {"open": "Open this box?", "discard": "Discard this piece?", "place": "Place the piece here?",
              "result": "Puzzle complete!"}

    @staticmethod
    def _text(frame, text, centre_y):
        size = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.42, 1)[0]
        cv2.putText(frame, text, (W // 2 - size[0] // 2, centre_y + size[1] // 2), cv2.FONT_HERSHEY_SIMPLEX,
                    0.42, (235, 235, 235), 1, cv2.LINE_AA)

    def _dialog_up(self):
        return self.dialog is not None and time.perf_counter() >= self.dialog_at

    def _settle(self):
        """Applies a discard (or a late placement) whose server answer has arrived."""
        if self.place_at is not None and time.perf_counter() >= self.place_at[0]:
            target, self.place_at = self.place_at[1], None
            self.held_at = 0.0
            self._place(target)
        if self.discard_at is not None and time.perf_counter() >= self.discard_at:
            self.discard_at = None
            self.held = None
            self.discarded += 1

    def _holding(self):
        self._settle()
        return self.held is not None and time.perf_counter() >= self.held_at

    @staticmethod
    def _near(x, y, point, rx=30, ry=14):
        return abs(x - point[0]) <= rx and abs(y - point[1]) <= ry

    # ------------------------------------------------------------------ input

    def click(self, x, y, button):
        open_before = self.dialog if self._dialog_up() and self.dialog != "result" else None
        self._click(x, y, button)
        if self.stale_dialog and open_before is not None and self.dialog is None:
            self.stale_kind = open_before
            self.stale_until = time.perf_counter() + self.stale_dialog

    def _click(self, x, y, button):
        self._settle()
        if self._invite_up():
            # On top of everything: clicks on it go to it, Yes accepts
            if 300 <= x <= 500 and 320 <= y <= 400:
                if self.invite_shown:
                    self.invite_clicks += 1
                if self._near(x, y, CONFIRM):
                    if self.invite_shown:
                        self.invites_accepted += 1
                    else:
                        self.invites_unseen_clicks += 1
                    self.invite = None
                elif self._near(x, y, NO_BUTTON, 20, 12):
                    self.invites_declined += 1
                    self.invite = None
                return
        if button == "right":
            if self._holding() and self.dialog is None:
                self.dialog = "discard"
                self.dialog_at = time.perf_counter() + self._delay(self.dialog_delay)
            return

        if self.decoy_at_result and button == "left" and time.perf_counter() < self.decoy_until \
                and self._near(x, y, self.decoy_at_result[:2], 24, 8):
            self.decoy_clicks += 1
            return
        if self.reask and self.dialog == "open" and button == "left" \
                and any(self._near(x, y, p, 20, 17) for p in self.slot_pos.values()):
            self.dialog_at = time.perf_counter() + self._delay(self.dialog_delay)
            self.reasked += 1
            return
        if self.dialog is not None:
            if not self._dialog_up():
                if self._near(x, y, CONFIRM):
                    self.early_confirms += 1
                return
            if self.dialog == "result":
                if self._near(x, y, self.result_button, 28, 8) and self.lost_result_clicks < self.lose_result_clicks:
                    self.lost_result_clicks += 1      # the game did not take this OK click
                    self.result_pressed = self.pressed_after_lost
                    return
                if self._near(x, y, self.result_button, 28, 8):
                    self.result_answered_after.append(time.perf_counter() - self.dialog_at)
                    self.dialog = None
                    self.board.clear()
                    self.cell_figure.clear()
                return
            if self.dialog_text and self._near(x, y, NO_BUTTON, 20, 12):
                # No: the question closes, nothing happens (a held piece stays
                # on the cursor and is drawn again)
                if self.dialog == "open":
                    self.slots[self.opening] += 1
                    self.opened -= 1
                    self.opened_by[self.opening] -= 1
                self.dialog = None
                self.pending_place = None
                self.no_answers += 1
                return
            if self._near(x, y, CONFIRM):
                if self.rng.random() < self.lose_confirms:
                    self.lost_confirms += 1
                    return
                if self.dialog == "place":
                    self.dialog = None
                    if self.server_refusals < self.refuse_places:
                        self.server_refusals += 1
                        self.held_at = time.perf_counter() + self.answer_delay
                    elif self.place_delay > 0:
                        self.place_at = (time.perf_counter() + self.place_delay, self.pending_place)
                        self.held_at = float("inf")     # off the cursor, not on the board yet
                    else:
                        self._place(self.pending_place)
                    self.pending_place = None
                    return
                if self.dialog == "open":
                    if self.gives_pieces:
                        if self.opening == "special":
                            self.held = SPECIAL
                        else:
                            self.held = self.pieces.pop(0) if self.pieces else self.rng.randrange(6)
                        self.held_at = time.perf_counter() + self._delay(self.piece_delay)
                elif self.discard_delay:
                    if self.discard_at is None:    # a second Yes does not hurry the server
                        self.discard_at = time.perf_counter() + self.discard_delay
                else:
                    self.held = None
                    self.discarded += 1
                self.dialog = None
            return

        for page, point in PAGES.items():
            if self._near(x, y, point, 12, 10):
                self.page = page
                self.page_clicks += 1
                return

        if self.carrying is not None and x >= INV_ORIGIN[0] and y >= INV_ORIGIN[1]:
            # Put a carried stack back into the inventory where it was clicked
            section, stack = self.carrying
            self.inventory.setdefault(self.page, []).append(
                (section, (x - INV_ORIGIN[0], y - INV_ORIGIN[1]), stack))
            self.carrying = None
            self.put_back += 1
            return

        if self.carrying is None:
            items = self.inventory.get(self.page, [])
            for item in items:
                section, (ix, iy), stack = item
                if self._near(x, y, (INV_ORIGIN[0] + ix, INV_ORIGIN[1] + iy), 18, 16):
                    self.carrying = (section, stack)
                    items.remove(item)
                    self.refills += 1
                    return

        for section, point in self.slot_pos.items():
            if self._near(x, y, point, 20, 17):
                if self.carrying is not None:
                    if self.lost_slot_clicks < self.lose_slot_clicks:
                        self.lost_slot_clicks += 1
                        return
                    if self.carrying[0] == section:
                        self.slots[section] += self.carrying[1]
                        self.carrying = None
                    return
                if self.place_at is not None:
                    # A placement the server has not answered yet: the client
                    # still has the piece (hidden) and ignores the crate
                    self.crate_clicks_while_placing += 1
                    return
                if self.held is not None:
                    self.errors.append("crate opened while a piece is on the cursor")
                    return
                if self.slots[section] > 0 and self.lose_crate_clicks \
                        and self.rng.random() < self.lose_crate_clicks:
                    self.lost_crate_clicks += 1
                    return
                if self.slots[section] > 0:
                    self.slots[section] -= 1
                    self.opened += 1
                    self.opened_by[section] += 1
                    if section == "special":
                        self.special_opened_on.append(len(self.board))
                    self.opening = section
                    self.dialog = "open"
                    self.dialog_at = time.perf_counter() + self._delay(self.dialog_delay)
                return

        gx, gy, gw, gh = self.grid
        if self._holding() and gx <= x < gx + gw and gy <= y < gy + gh:
            self.board_clicks += 1
            if self.board_clicks in self.stray_discard_on_board:
                self.stray_discard_dialogs += 1
                self.dialog = "discard"
                self.dialog_at = time.perf_counter() + self._delay(self.dialog_delay)
                return
            if self.rng.random() < self.lose_clicks:
                self.lost += 1
                return
            cells = figure_cells(self.held)
            wc = max(c for c, _ in cells) + 1
            hc = max(r for _, r in cells) + 1
            # As a real client: the cell under the cursor, minus the grip,
            # with the piece's box pushed back inside the board.
            dc, dr = self.grips.get(self.held, (0, 0))
            col0 = min(max(int((x - gx) // self.cell) - dc, 0), 6 - wc)
            row0 = min(max(int((y - gy) // self.cell) - dr, 0), 4 - hc)
            target = [(col0 + c, row0 + r) for c, r in cells]
            if self.hitch:
                self.frozen_frame = self._render()
                self.frozen_until = time.perf_counter() + self.hitch
            if any((c, r) in self.board for c, r in target):
                # "The piece does not fit there": nothing happens, the piece stays held.
                self.refused.append((self.held, target))
                self.errors.append(f"illegal placement of figure {self.held} at {target}")
                return
            if self.place_dialog:
                self.pending_place = target
                self.dialog = "place"
                self.dialog_at = time.perf_counter() + self._delay(self.dialog_delay)
                return
            self._place(target)
            return

        if button == "left" and self._holding():
            # A left click beside the board with a piece held asks to discard
            # it, as on a real client.
            self.stray_discard_dialogs += 1
            self.dialog = "discard"
            self.dialog_at = time.perf_counter() + self._delay(self.dialog_delay)
        elif button == "left" and not (gx <= x < gx + gw and gy <= y < gy + gh):
            self.world_clicks += 1

    def _place(self, target):
        for cell in target:
            self.board.add(cell)
            self.cell_figure[cell] = self.held
        if self.held == SPECIAL:
            self.special_placed += 1
        self.held = None
        self.placed += 1
        if self.scene_change_after is not None and not self.scene_changed \
                and self.placed >= self.scene_change_after:
            self.scene_changed = True
            rng = np.random.default_rng(self.placed + 7)
            gray = cv2.GaussianBlur(rng.integers(60, 200, size=(H, W), dtype=np.uint8), (7, 7), 0)
            changed = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
            if self.scene_change_area:
                x, y, w, h = self.scene_change_area
                self.background = self.background.copy()
                self.background[y:y + h, x:x + w] = changed[y:y + h, x:x + w]
            else:
                self.background = changed
        if len(self.board) == 24:
            self.completed += 1
            if self.clears_at_result:
                self.board.clear()
                self.cell_figure.clear()
            if self.decoy_at_result:
                self.decoy_until = time.perf_counter() + self.decoy_at_result[2]
            if self.shows_result:
                self.dialog = "result"
                self.dialog_at = time.perf_counter() + self.result_delay

    # ----------------------------------------------------------------- render

    def _paste(self, frame, img, center):
        h, w = img.shape[:2]
        x1, y1 = center[0] - w // 2, center[1] - h // 2
        fx1, fy1 = max(0, x1), max(0, y1)
        fx2, fy2 = min(W, x1 + w), min(H, y1 + h)
        if fx2 <= fx1 or fy2 <= fy1:
            return
        part = img[fy1 - y1:fy2 - y1, fx1 - x1:fx2 - x1]
        if part.shape[2] == 4:
            alpha = part[:, :, 3:4] > 24
            frame[fy1:fy2, fx1:fx2] = np.where(alpha, part[:, :, :3], frame[fy1:fy2, fx1:fx2])
        else:
            frame[fy1:fy2, fx1:fx2] = part

    def render(self):
        if self.frozen_frame is not None:
            if time.perf_counter() < self.frozen_until:
                return self.frozen_frame.copy()
            self.frozen_frame = None
        return self._render()

    def _render(self):
        frame = self.background.copy()
        if self.confirm_flicker and int(time.perf_counter() / self.flicker_period) % 2:
            # The world behind the Confirm button moving (drawn under any dialog)
            cx, cy = CONFIRM
            area = frame[cy - 20:cy + 20, cx - 40:cx + 40]
            area[:] = np.clip(area.astype(np.int16) + self.confirm_flicker, 0, 255).astype(np.uint8)
        gx, gy, gw, gh = self.grid
        if self.puzzle_at is not None:
            px, py = self.puzzle_at
            ph, pw = self.puzzle_window.shape[:2]
            frame[py:py + ph, px:px + pw] = self.puzzle_window
            for (col, row), figure in list(self.cell_figure.items()):
                self._paste(frame, self.cell_sprites[figure],
                            (gx + col * PUZZLE_CELL + 16, gy + row * PUZZLE_CELL + 16))
            for section, point in self.slot_pos.items():
                if self.slots[section] > 0:
                    self._paste(frame, self.slot_crate_img[section], point)
        else:
            frame[gy:gy + gh, gx:gx + gw] = self.grid_img
            for (col, row), figure in list(self.cell_figure.items()):
                tile = self.piece_img[figure]
                color = tile[tile[:, :, 3] > 24][:, :3].mean(axis=0)
                cv2.rectangle(frame, (gx + col * CELL + 2, gy + row * CELL + 2),
                              (gx + (col + 1) * CELL - 3, gy + (row + 1) * CELL - 3),
                              tuple(int(v) for v in color), -1)
            for section, point in SLOTS.items():
                if self.slots[section] > 0:
                    self._paste(frame, self.crate_img[section], point)
                else:
                    pass   # an empty slot is just the dark window background
        for page, (px, py) in PAGES.items():
            shade = 120 if page == self.page else 62
            cv2.rectangle(frame, (px - 12, py - 9), (px + 12, py + 9), (shade, shade, shade), -1)
        if self.page not in self.full_pages and self.empty_slot_img is not None:
            self._paste(frame, self.empty_slot_img, FREE_SLOT)
        for section, (ix, iy), _ in self.inventory.get(self.page, []):
            self._paste(frame, self.crate_img[section], (INV_ORIGIN[0] + ix, INV_ORIGIN[1] + iy))
        if self.carrying is not None:
            self._paste(frame, self.crate_img[self.carrying[0]], self.cursor)
        if self.decoy_at_result and time.perf_counter() < self.decoy_until:
            dx, dy = self.decoy_at_result[:2]
            cv2.rectangle(frame, (dx - 70, dy - 40), (dx + 70, dy + 18), (70, 70, 70), -1)   # a dialog's board
            cv2.rectangle(frame, (dx - 24, dy - 8), (dx + 24, dy + 8), (200, 200, 200), -1)
        if self._dialog_up() and self.dialog == "result":
            bx, by = self.result_button
            cv2.rectangle(frame, (bx - 120, by - 50), (bx + 120, by + 22), (70, 70, 70), -1)
            shade = min(255, self.dialog_shade + 20) if self.result_pressed else self.dialog_shade
            if self.hover_lit and self._near(self.cursor[0], self.cursor[1], self.result_button, 28, 8):
                shade = min(255, shade + self.hover_lit)
            cv2.rectangle(frame, (bx - 28, by - 8), (bx + 28, by + 8), (shade,) * 3, -1)
            if self.dialog_text:
                self._text(frame, self._TEXTS["result"], by - 40)
        elif self._dialog_up() or (self.stale_kind and time.perf_counter() < self.stale_until):
            cv2.rectangle(frame, (300, 320), (500, 400), (70, 70, 70), -1)
            cv2.rectangle(frame, (CONFIRM[0] - 30, CONFIRM[1] - 12), (CONFIRM[0] + 30, CONFIRM[1] + 12),
                          (self.dialog_shade,) * 3, -1)
            if self.dialog_text:
                shown = self.dialog if self._dialog_up() else self.stale_kind
                self._text(frame, self._TEXTS.get(shown, ""), CONFIRM[1] - 40)
                cv2.rectangle(frame, (NO_BUTTON[0] - 20, NO_BUTTON[1] - 12), (NO_BUTTON[0] + 20, NO_BUTTON[1] + 12),
                              (self.dialog_shade,) * 3, -1)      # its No
        if self._invite_up():
            cv2.rectangle(frame, (300, 320), (500, 400), (70, 70, 70), -1)
            cv2.rectangle(frame, (CONFIRM[0] - 30, CONFIRM[1] - 12), (CONFIRM[0] + 30, CONFIRM[1] + 12),
                          (self.dialog_shade,) * 3, -1)
            self._text(frame, self.invite[0], CONFIRM[1] - 40)
            self.invite_shown = True
            cv2.rectangle(frame, (CONFIRM[0] + 50, CONFIRM[1] - 12), (CONFIRM[0] + 90, CONFIRM[1] + 12),
                          (self.dialog_shade,) * 3, -1)      # its No
        if self.crate_tooltip:
            self._draw_crate_tooltip(frame)
        hidden = self.dialog == "place" or (self.hide_on_discard and self.dialog == "discard")
        if self._holding() and not hidden:
            # A real client stops drawing the piece while it asks where to place it
            self._paste(frame, self.piece_img[self.held], self.cursor)
        elif self.stray_color:
            # Something colored under an empty cursor, of no piece's color
            # (a real dialog's red marks or a character there: 88 such pixels)
            x, y = self.cursor
            cv2.rectangle(frame, (x - 3, y - 7), (x + 3, y + 7), (200, 145, 160), -1)
        return frame

    def _draw_crate_tooltip(self, frame):
        cx, cy = self.cursor
        for section, (sx, sy) in self.slot_pos.items():
            if self.slots[section] > 0 and abs(cx - sx) <= 16 and abs(cy - sy) <= 16:
                x1, y1, x2, y2 = cx - 60, cy + 18, min(W, cx + 120), min(H, cy + 92)
                box = frame[y1:y2, x1:x2]
                box[:] = (box.astype(np.uint16) * 2 // 5).astype(np.uint8)   # see-through dark box
                cv2.rectangle(frame, (x1, y1), (x2 - 1, y2 - 1), (120, 120, 120), 1)
                for i, line in enumerate(("Fish Puzzle Box", "Gives a puzzle piece", "for the Fish Puzzle")):
                    cv2.putText(frame, line, (x1 + 6, y1 + 18 + 22 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.42,
                                (240, 240, 240), 1, cv2.LINE_AA)
                return

    def grab(self, x, y, w, h):
        frame = self.render()
        out = np.zeros((h, w, 3), np.uint8)
        x1, y1 = max(0, x), max(0, y)
        x2, y2 = min(W, x + w), min(H, y + h)
        if x2 > x1 and y2 > y1:
            out[y1 - y:y2 - y, x1 - x:x2 - x] = frame[y1:y2, x1:x2]
        return out
