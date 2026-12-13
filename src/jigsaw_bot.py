"""
Automation loop for the Metin2 Fishing Jigsaw event minigame.
"""

from __future__ import annotations

import collections
import math
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace as dc_replace
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

import cv2
import numpy as np

from jigsaw_detector import CrateSlotState, CrateTarget, JigsawActionResult, JigsawDetector, JigsawGridResult
import diag
import humanize
from i18n import N_, T, prefixed
from humanize import Humanizer
from input_backend import create_mouse_backend
import screen_capture
from screen_capture import WindowCapture, frame_usable, window_frame_usable
import inventory_layout
import dialog_watch
from utils import DEBUG_MODE_EN, DEBUG_PRINTS, get_project_root, get_resource_path, input_lock
from window_manager import WindowManager

try:
    from pynput import keyboard
    from pynput.keyboard import Key
except ImportError:
    keyboard = None
    Key = None


# Shared F5-pause listener: one OS hook for all bots, fans out to subscribers.
# Per-bot listeners would otherwise multiply with the number of windows.
_listener_lock = threading.Lock()
_listener_subscribers: List["JigsawBot"] = []
_shared_listener: Optional["keyboard.Listener"] = None


_F5_DEBOUNCE = 0.5          # seconds: a held F5 repeats, and each repeat would toggle again
_last_f5 = float("-inf")


def _shared_on_press(key) -> None:
    global _last_f5
    if Key is None or key != Key.f5:
        return
    with _listener_lock:
        now = time.monotonic()
        if now - _last_f5 < _F5_DEBOUNCE:
            return
        _last_f5 = now
        subscribers = list(_listener_subscribers)
    target = pause_target([bot.paused for bot in subscribers])
    for bot in subscribers:
        try:
            bot._on_f5_pressed(target)
        except Exception:
            diag.exc()
            pass


def pause_target(paused_states: Iterable[bool]) -> bool:
    """One F5 / PAUSE decision for all windows: True (pause everything) while
    any window is still running, False (resume everything) only when all are
    paused. The old rule, "resume when any window is paused", turned F5 into
    a resume as soon as one window had paused itself (puzzle not found):
    the others went on clicking however often F5 was pressed (diag
    20261122_091635)."""
    states = list(paused_states)
    return not states or not all(states)


class InputInterrupted(BaseException):
    """Raised by the input gate (Humanizer.gate) when the bot was paused or
    stopped in the middle of a round: the move or click is not sent, and
    the round ends there. A BaseException, so the ``except Exception``
    guards around single steps do not swallow it."""


def _register_pause_subscriber(bot: "JigsawBot") -> None:
    global _shared_listener
    if keyboard is None or Key is None:
        return
    with _listener_lock:
        if bot not in _listener_subscribers:
            _listener_subscribers.append(bot)
        if _shared_listener is None:
            _shared_listener = keyboard.Listener(on_press=_shared_on_press)
            _shared_listener.daemon = True
            _shared_listener.start()


def _unregister_pause_subscriber(bot: "JigsawBot") -> None:
    global _shared_listener
    with _listener_lock:
        if bot in _listener_subscribers:
            _listener_subscribers.remove(bot)
        if not _listener_subscribers and _shared_listener is not None:
            try:
                _shared_listener.stop()
            except Exception:
                diag.exc()
                pass
            _shared_listener = None


_ROOT = get_project_root()

from jigsaw_solver.deterministic import get_solver  # noqa: E402
from jigsaw_solver.jigsaw import FIGURES, Jigsaw, N, SKIP_ACTION  # noqa: E402

FULL_BOARD_MASK = (1 << (N * 6)) - 1


@dataclass(frozen=True)
class PieceSpec:
    piece_id: str
    mask: int
    figure_index: Optional[int]
    max_offset: Tuple[int, int]


def _mask_from_offsets(offsets: Iterable[Tuple[int, int]]) -> int:
    mask = 0
    for x, y in offsets:
        action = x * N + y
        mask |= (1 << (N * 6 - 1)) >> action
    return mask


@dataclass
class LayoutProblem:
    """A place the bot would click or rest the cursor that is not safe."""
    what: str            # "confirm" or "park"
    lies_on: str         # "puzzle grid", "normal crate slot", "special crate slot", "inventory"
    point: Tuple[int, int]
    message: str         # what is wrong and what to do, for the user
    help_topic: str      # help_visuals topic that shows it


# dialog_watch.PATCH half width, plus a margin: the watched Confirm area
CONFIRM_PATCH_HALF_W = 20 + 6


def piece_watch_point(confirm: Tuple[int, int], grid_w: Optional[float],
                      win_w: Optional[int]) -> Optional[Tuple[int, int]]:
    """Where a held piece leaves the watched Confirm area uncovered: far
    enough beside Confirm for the widest piece (3 cells) drawn at the cursor.
    Right of Confirm, else left of it; None when neither fits in the window."""
    cx, cy = int(confirm[0]), int(confirm[1])
    try:
        cell = float(grid_w) / 6.0
    except (TypeError, ValueError):
        cell = JigsawDetector.DEFAULT_GRID_SIZE[0] / 6.0
    half_piece = int(round(1.5 * cell))
    offset = CONFIRM_PATCH_HALF_W + half_piece + 1
    if win_w is None or cx + offset + half_piece < win_w:
        return (cx + offset, cy)
    if cx - offset - half_piece >= 0:
        return (cx - offset, cy)
    return None


def rest_point(config: dict, grid_w: Optional[float], win_w: Optional[int]) -> Optional[Tuple[int, int]]:
    """Where the cursor rests between clicks, holding a piece or not. The
    discard dialog is watched with the piece there (piece_watch_point), so a
    discard right-clicks where the cursor already is: resting 24 px right of
    Confirm instead, every discard went to the watch point, back for the
    right-click and over again (diag 20261122_093507)."""
    confirm = config.get("confirm_button_pos")
    try:
        cx, cy = int(confirm[0]), int(confirm[1])
    except (TypeError, ValueError, IndexError):
        return None
    point = piece_watch_point((cx, cy), grid_w, win_w)
    if point is not None:
        return point
    return (cx + int(config.get("jigsaw_post_crate_cursor_right_px", 24)), cy)


def layout_problem(config: dict, win_w: Optional[int] = None, win_h: Optional[int] = None,
                   grid_bounds=None, crate_slots: Optional[Dict[str, Tuple[int, int]]] = None
                   ) -> Optional[LayoutProblem]:
    """Checks the jigsaw layout before a start: the Confirm point and the
    point the cursor rests at (beside it, holding a piece) must lie clear of
    the puzzle grid, the crate slots and the inventory. The bot clicks the
    Confirm point whenever it believes a dialog is up, and parks a held piece
    at the other point: over the grid either one would place a piece blind.

    The usual cause is the puzzle window itself: the game opens its confirm
    dialog ("open the crate?") in the middle of the screen, so a puzzle
    window placed under it has the dialog's buttons over its grid.
    ``grid_bounds`` / ``crate_slots``: where the puzzle window was found in
    this game window (default: the grid defined by hand, slots placed
    relative to it).
    Returns None when the layout is fine or cannot be checked."""
    confirm = config.get("confirm_button_pos")
    bounds = grid_bounds if grid_bounds is not None else config.get("jigsaw_grid_bounds")
    try:
        cx, cy = int(confirm[0]), int(confirm[1])
        gx, gy, gw, gh = [int(round(float(v))) for v in bounds]
    except (TypeError, ValueError, IndexError):
        return None
    park = rest_point(config, gw, win_w) or (cx, cy)
    detector = JigsawDetector(config)
    slots = detector._crate_slot_centers(JigsawGridResult(True, (gx, gy, gw, gh), [], 0, 1.0,
                                                          crate_slots=crate_slots))
    strip = None
    if win_w and win_h:
        try:
            rect, source = inventory_layout.strip_rect(
                config, int(win_w), int(win_h),
                int(config.get("inventory_capture_width", inventory_layout.FALLBACK_WIDTH)),
                int(config.get("inventory_y_offset", inventory_layout.FALLBACK_TOP)))
            if source == "tabs":
                strip = rect
        except Exception:
            diag.exc("layout check: inventory strip")
    pad = 6
    fix_window = T("Move the puzzle window away from the middle of the game screen (for example to the "
                   "top left), so the game's confirm dialog no longer covers it. Then press Set Confirm "
                   "again (and Define Grid, if you defined the grid by hand).")
    for what, (x, y) in (("confirm", (cx, cy)), ("park", park)):
        lies_on = None
        if gx - pad <= x < gx + gw + pad and gy - pad <= y < gy + gh + pad:
            lies_on = N_("puzzle grid")
        else:
            for section, (sx, sy) in slots.items():
                if abs(x - sx) <= 22 and abs(y - sy) <= 20:
                    lies_on = (N_("normal crate slot") if section == "normal" else
                               N_("special crate slot") if section == "special" else f"{section} crate slot")
                    break
        if lies_on is None and strip is not None:
            ix, iy, iw, ih = strip
            if ix <= x < ix + iw and iy <= y < iy + ih:
                lies_on = N_("inventory")
        if lies_on is None:
            continue
        if what == "confirm":
            head = T("The Confirm point ({x}, {y}) lies on the {lies_on}. The bot clicks it every time it "
                     "confirms a dialog; there it would click the {lies_on} instead whenever the dialog is "
                     "slow to appear.", x=x, y=y, lies_on=lies_on)
        else:
            head = T("While it holds a piece, the bot rests the cursor beside the Confirm point, at "
                     "({x}, {y}) — that is on the {lies_on}, where the held piece could be dropped by "
                     "accident.", x=x, y=y, lies_on=lies_on)
        if lies_on == "inventory":
            fix = T("Move the puzzle window so the game's confirm dialog does not open over the inventory "
                    "(or move the inventory), then press Set Confirm again.")
        else:
            fix = fix_window
        return LayoutProblem(what, lies_on, (x, y), T("{head}\n\n{fix}", head=head, fix=fix), "jigsaw_layout")
    return None


class JigsawBot:
    """Runs one jigsaw automation worker for one game window."""

    _CAPTURE_STOP_AFTER = 30.0   # seconds without a usable frame before the worker stops

    def __init__(
        self,
        window_manager: WindowManager,
        config: dict,
        bot_id: int = 0,
        on_status_update=None,
        on_progress_update=None,
        on_bot_stop=None,
        on_pause_change=None,
    ):
        self.window_manager = window_manager
        self.config = config
        self.bot_id = bot_id
        self.diag_tag = f"W{bot_id + 1}"
        try:
            window_manager.diag_tag = self.diag_tag
        except Exception:
            pass
        self.on_status_update = on_status_update
        self.on_progress_update = on_progress_update
        self.on_bot_stop = on_bot_stop
        self.on_pause_change = on_pause_change
        self.detector = JigsawDetector(config)
        self.capture = WindowCapture(
            window_manager, config.get("capture_backend", "auto"), log=self._status)
        self.running = False
        self.paused = False
        self.solver = None
        self.dry_run = bool(config.get("jigsaw_dry_run", False))
        self.debug_dir = os.path.join(_ROOT, "debug_jigsaw")
        self.pieces = self._build_piece_registry()
        self.crates_completed = 0
        self.confirm_button_pos = self._configured_point("confirm_button_pos")
        self.discard_action_pos = self._configured_point("drop_button_pos")
        # Inventory strip: below the configured page tabs (see _inventory_rect).
        # These two only describe the fixed strip used when no tab is set.
        self._inventory_width = int(config.get("inventory_capture_width", inventory_layout.FALLBACK_WIDTH))
        self._inventory_y_offset = int(config.get("inventory_y_offset", inventory_layout.FALLBACK_TOP))
        self._inv_rect: Optional[Tuple[int, int, int, int]] = None
        self._tab_check_seen = False
        self._tab_check_misses = 0
        self._tab_check_off = False
        self._current_inv_page = 0
        # True once the inventory was seen to have room for this board's
        # reward; looked at again when the next board starts.
        self._room_checked = False
        self._crate_template_cache: Dict[str, List[Tuple[str, np.ndarray, int, int]]] = {}
        self._debug_lock = threading.Lock()
        self._debug_events: List[dict] = []
        self._debug_snapshot: dict = {"status": "Created"}
        self.step_mode = False
        self._step_event = threading.Event()
        self._last_detected_piece_id: Optional[str] = None
        self._last_detected_figure_index: Optional[int] = None
        # Crate kinds that were searched for in every inventory page and not
        # found: not searched again in this run.
        self._exhausted_sections: Set[str] = set()
        self._layout_checked_for: Optional[Tuple[int, int, int, int]] = None   # grid the layout was checked for
        self._check_hand: Optional[Tuple[int, int]] = None  # look for a held piece here before the next crate
        self._crate_confirm_baseline: Optional[np.ndarray] = None  # confirm area before the last crate click
        self._confirm_clear: Optional[np.ndarray] = None   # confirm area last seen with no dialog up
        self._clear_scene: Optional[np.ndarray] = None     # the whole window then, small and gray (_scene_moved)
        self._clear_scene_at = -1e9
        self._board_look = None         # (mean, std, spread) of the dialogs' board, learned from the crate's dialog
        self._board_candidate = None    # ... as seen on the last crate dialog, kept once a piece came
        self._last_window_bgr: Optional[np.ndarray] = None   # the frame _gray_window last read
        self._hand_rounds = 0           # rounds played from the hand since the last crate
        self._no_answers = 0            # game questions answered No since a placement last landed
        self._crate_yes_at: Optional[float] = None      # when the last crate's Yes was pressed
        self._piece_arrivals: collections.deque = collections.deque(maxlen=20)  # s from crate Yes to piece seen
        self._stale_settled_at = -1e9   # when a dialog over Confirm last proved to stay (not just still drawn)
        self._unknown_streak = 0        # consecutive crates without a recognizable piece
        self._unverified_streak = 0     # consecutive placements the board never showed
        self._refused_streak = 0        # placements in a row the game did not accept (piece discarded)
        self._discard_streak = 0        # rounds in a row that ended in a discard of any kind
        self._suspect_mask = 0          # cells a refused placement aimed at: treated as filled
        self._suspect_board = 0         # the board read when they became suspect
        # Servers differ in how the click becomes a placement (see
        # _note_landing_shift and _bbox_refusal). Both are learned from what
        # the game does and change nothing on a server that places pieces
        # where they are aimed. The aim corrections (_landing_correction) are
        # shared by the windows and saved in the settings; the shifts seen
        # on the way there are counted per window.
        self._landing_shift_seen: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
        self._place_action: Optional[Tuple[PieceSpec, int]] = None   # spec + action of the placement being checked
        self._bbox_fit = False          # this client wants a piece's whole bounding box free
        self._bbox_disproven = False    # a piece was accepted with a filled cell in its bounding box
        self._last_click_sent = False   # the last _click_window_point really clicked
        self._result_baseline = None    # {OK point: its area with no dialog up} (taken before a crate)
        self._last_placement_matched = False   # the last placement showed up exactly as predicted
        self.boards_completed = 0
        self._switched = False          # the last _focus() was a real window switch
        self._capture_bad_since: Optional[float] = None   # first unusable full-window frame in a row
        self.stop_reason: Optional[str] = None
        self._last_focus_log = 0.0
        # How a click is sent (see _press). The game reads the mouse once per
        # frame: a press and release in the same millisecond, 12 ms after the
        # cursor jumped onto a button, was lost on a real client (diag
        # 20261122_002413). The fishing bot's UI click (cursor settles 100 ms,
        # button held 50 ms) always worked, but four such clicks per crate
        # were ~60 % of the ~1 s each crate held the one mouse, so four
        # windows opened no more crates than one (diag 20261122_132850). A
        # click in the window that already has the focus rests 40 ms; the
        # first one after a focus switch keeps the full 100 ms (the game has
        # to notice the cursor first). A quick click the game does not take
        # brings back the careful timing for a while (_click_lost).
        self._glide = max(0.0, float(config.get("jigsaw_cursor_glide", 0.0)))
        self._hover_settle = max(0.0, float(config.get("jigsaw_click_hover", 0.04)))
        self._switch_hover = max(0.0, float(config.get("jigsaw_click_hover_switch", 0.10)))
        self._click_hold = max(0.0, float(config.get("jigsaw_click_hold", 0.035)))
        self._release_settle = max(0.0, float(config.get("jigsaw_click_release", 0.02)))
        self._careful_hover = max(self._hover_settle, self._switch_hover)
        self._careful_hold = max(self._click_hold, float(config.get("jigsaw_click_hold_careful", 0.05)))
        self._last_click_quick = False  # the last press went out with the quick timing
        # (cursor_rel, Confirm-area baseline, watch point, deadline) of a
        # discard whose piece is checked gone when the next round starts.
        self._discard_check: Optional[tuple] = None
        # Does this server ask "Place the piece here?" after a click on the
        # board? Learned once (see _place_click) and saved; None until known.
        self.on_setting_learned = None   # callback(key, value): the GUI saves it in the settings
        self.on_problem = None           # callback(text): paused or stopped by itself (the GUI alerts)
        saved = self._setting("jigsaw_place_dialog")
        self._place_dialog: Optional[bool] = saved if isinstance(saved, bool) else None
        self._place_baseline: Optional[np.ndarray] = None   # Confirm area right before the last placement click
        self._last_place_confirmed = False   # the last placement was answered on its dialog
        self._result_before: Optional[np.ndarray] = None   # gray window before the last piece of a board
        self._learned_result_point: Optional[Tuple[int, int]] = None   # where the result OK was found last
        self._result_look = None        # (OK point, its patch, its message line) when the bot last clicked it
        self._result_look_at = 0.0      # when that look was taken
        self._stale_dialog_rounds = 0   # rounds in a row that found a dialog still open before a crate
        # Message lines of the bot's own dialogs ("Open this box?", the
        # discard and place questions), learned the first time each came
        # after its click (see _own_dialog), and since when a dialog that is
        # none of them has been open over the Confirm button.
        self._own_texts = {}
        self._last_text = {}            # kind -> text of its last dialog confirmed, not proven yet
        self._foreign_seen_at = -1e9    # perf_counter of the last foreign dialog seen
        self._text_on_open = None       # message line of the dialog the last dialog wait saw come up
        self._full_board_tried = False  # a full board found at a round start was handled once
        self._left_open_place = None    # (perf_counter, board before) of a place Yes whose effect was not seen
        self._placement_seen = True     # the last placement click's piece showed up on the board
        self._last_pre_place = None     # gray window right before the last placement click (no dialog up)
        self._board_after_place = None  # board mask read after the last placement (None: not read)
        self._asked = (None, -1e9)      # (dialog kind, perf_counter) of the bot's last click that brings one
        self._first_round = True
        self._foreign_since = None
        # The last crate click brought up its dialog (and Yes went out): True;
        # it did not: False; nothing could be clicked (window not in front): None.
        self._crate_dialog_seen: Optional[bool] = True
        self._dialog_seen_as: Optional[str] = None   # the wait that saw the last dialog ("dialog" / "late dialog")
        self._crate_dialog_as: Optional[str] = None  # ... for the last crate's "Open this box?"
        self._no_dialog_rounds = 0      # rounds in a row whose crate never brought up a dialog
        # This bot holds input_lock for its whole round (see _begin_round_hold).
        self._round_held = False
        # Debug snapshots/events are expensive (frame copies, lock); skip when no UI is attached.
        self._debug_consumer = False

        # Humanizer — when disabled, wrappers forward directly to pyautogui (current behavior).
        self.mouse_backend = create_mouse_backend(
            config,
            status_callback=self.on_status_update,
            bot_id=self.bot_id,
        )
        self.human = Humanizer(
            enabled=bool(config.get("human_like_clicking", False)),
            mouse_backend=self.mouse_backend,
        )
        self.human.diag_tag = self.diag_tag
        self.human.window_rect = getattr(window_manager, "get_window_rect", None)
        self.human.gate = self._input_gate
        self.human.cover_check = getattr(window_manager, "covering_window", None)
        self.human.on_covered = lambda title: self._status(
            T("A window ({title}) covers the game where the bot clicks — click not sent. Close it.", title=title))

    def start(self) -> None:
        diag.set_thread_tag(self.diag_tag)
        humanize.CHECK_USER_INPUT = bool(self.config.get("pause_on_mouse_move", True))
        humanize.forget_cursor()
        if diag.ENABLED:
            self._diag_header()
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] start() called; dry_run={self.dry_run}")
        self.running = True

        # Subscribe to the shared F5-pause listener (one OS hook for all bots).
        _register_pause_subscriber(self)
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] subscribed to shared keyboard listener (F5 to pause/resume)")

        try:
            if self.confirm_button_pos is None:
                self._status(T("Jigsaw bot requires Confirm Button Coords in Fishbot action coordinates"))
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] start() aborted: confirm_button_pos not configured")
                return
            if not self.config.get("jigsaw_grid_bounds") and not self.detector.auto_grid():
                self._status(T("Jigsaw bot requires Define Grid setup before starting"))
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] start() aborted: jigsaw_grid_bounds not configured")
                return
            if getattr(self.window_manager, "input_blocked", lambda: None)() is True:
                # Windows would drop every click: the game runs as
                # administrator and the bot does not (see FishingBot)
                self.stop_reason = "input_blocked"
                diag.event("DECISION", "STOP reason=input_blocked", kind="stop", tag=self.diag_tag, recent=True)
                self._status(T("Not started: this game runs as administrator and the bot does not, so "
                               "Windows blocks every click the bot sends to it. Close the bot and "
                               "start it as administrator (right-click → Run as administrator)."))
                self._report_problem(T("Not started: start the bot as administrator"))
                return
            screen_capture.register_active(self.capture)
            self._status(T("Jigsaw bot started"))
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] loading solver…")
            self.solver = get_solver()
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] solver loaded; entering run loop")
            self._activate_window_for_jigsaw(T("Activate jigsaw window before solver loop"))
            if not self._refuse_overlapping_windows():
                return
            if self.detector.auto_grid():
                # Where the puzzle window is in this game window, for the
                # layout check (not found yet: checked when it is found).
                frame = self.capture_full_window()
                if frame is not None:
                    self.detector.detect_grid(frame)
            problem = self._point_layout_problem()
            if problem:
                self.stop_reason = "bad_layout"
                diag.event("DECISION", "STOP reason=bad_layout", kind="stop", tag=self.diag_tag, recent=True)
                self._status(T("Not started: {problem}", problem=problem))
                self._report_problem(T("Not started: {problem}", problem=problem))
                return
            self._run_loop()
        except Exception as e:
            # Without this the worker thread died silently (the traceback goes
            # to a console the packaged app does not have).
            diag.exc("jigsaw bot stopped by an error", tag=self.diag_tag)
            self._status(T("Jigsaw bot stopped by an error: {name}: {e}", name=type(e).__name__, e=e))
            self._report_problem(T("Jigsaw bot stopped by an error: {name}: {e}", name=type(e).__name__, e=e))
            if DEBUG_PRINTS:
                import traceback
                traceback.print_exc()
        finally:
            self.running = False
            self._status(T("Jigsaw bot stopped"))
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] stopped; crates_completed={self.crates_completed}")

            _unregister_pause_subscriber(self)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] unsubscribed from shared keyboard listener")
            try:
                self.capture.close()
            except Exception:
                diag.exc(tag=self.diag_tag)
                pass

            if self.on_bot_stop:
                self.on_bot_stop(self.bot_id)

    def stop(self) -> None:
        diag.log("DECISION", "stop requested", tag=self.diag_tag)
        self.running = False
        self._step_event.set()  # unblock any waiting iteration

    def set_step_mode(self, enabled: bool) -> None:
        self.step_mode = enabled
        if not enabled:
            self._step_event.set()  # release the loop if it's waiting

    def step(self) -> None:
        """Advance exactly one iteration when step mode is active."""
        self._step_event.set()

    def _on_f5_pressed(self, paused: Optional[bool] = None) -> None:
        """Invoked by the shared listener when F5 is pressed. Sets the pause
        state decided for all windows (toggles when called without one)."""
        paused = (not self.paused) if paused is None else bool(paused)
        if paused == self.paused:
            return
        if not paused:
            humanize.forget_cursor()   # where the player left the cursor is fine
        self.paused = paused
        status_msg = T("Jigsaw bot paused (press F5 to resume)") if self.paused else T("Jigsaw bot resumed")
        self._status(status_msg)
        if self.on_pause_change is not None:
            try:
                self.on_pause_change(self.bot_id, self.paused)
            except Exception:
                diag.exc(tag=self.diag_tag)
                pass
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] F5 pressed: paused={self.paused}")

    def set_debug_consumer(self, attached: bool) -> None:
        """Toggle whether debug snapshots/events are recorded. Default: off."""
        self._debug_consumer = bool(attached)

    def _input_gate(self) -> None:
        """Before every cursor move and click: nothing more is sent once the
        bot is paused or stopped. Pausing used to be looked at only when a
        round began, so the round in progress went on clicking (a crate's
        Yes, a discard and its confirm) for up to a second after F5."""
        if not self.running or self.paused:
            raise InputInterrupted("stopped" if not self.running else "paused")

    @contextmanager
    def _hold(self):
        """input_lock for one input sequence, unless this bot already holds
        it for its whole round (the lock is not re-entrant)."""
        if input_lock.held_by_me():
            yield
            return
        with input_lock:
            yield

    def _begin_round_hold(self) -> None:
        """Takes the shared mouse for the whole round: crate, Yes, the look at
        the piece, its placement or discard and that Yes. Handed over after
        every step instead, the two bots of diag 20261122_093507 swapped the
        cursor about 10 times and the focus 5 times per crate (4-5 and 1 are
        needed): a window stops drawing its held piece while the other one
        has the cursor, so every look at it first took the focus and the
        cursor back. The game answers within ~30 ms, so a round is the bot's
        own click timing (~1 s) and taking turns per crate costs no speed.
        Nothing to hold in a dry run (no input at all)."""
        if self.dry_run or self._round_held or input_lock.held_by_me():
            return
        input_lock.acquire()
        self._round_held = True

    def _end_round_hold(self) -> None:
        """Lets the other windows have the mouse (end of a round, or before a
        wait that sends nothing, like the result dialog's)."""
        if self._round_held:
            self._round_held = False
            # A round holds the mouse ~1 s by design; only an unusual one is logged.
            input_lock.release(long_hold=float(self.config.get("jigsaw_round_hold_log", 3.0)))

    def _lend_round_hold(self, why: str) -> Optional[int]:
        """Before a wait that sends nothing and needs nothing at the cursor
        (the board showing a placed piece, a late piece): lets the windows
        waiting for the mouse have it meanwhile. With the lock 99% busy from
        two windows on, such waits otherwise held every other window up
        (docs/perf-audit-2026-12-07.md). Nothing changes when no other window
        waits (one window). Returns a token for _take_back_round_hold, or
        None when the hold was kept."""
        if not self._round_held or self.dry_run or not input_lock.contended() \
                or not self.config.get("jigsaw_lend_mouse_in_waits", True):
            return None
        self._end_round_hold()
        if diag.ENABLED:
            diag.log("LOCK", f"mouse lent to the other windows ({why})", tag=self.diag_tag)
        return input_lock.acquire_count()

    def _take_back_round_hold(self, lent: Optional[int], cursor_rel: Optional[Tuple[int, int]]) -> bool:
        """Takes the round's hold back after _lend_round_hold (``lent`` its
        token; None: it was kept, nothing to do). When another window had the
        mouse meanwhile, the cursor (and a piece held on it) is brought back to
        ``cursor_rel`` before anything else looks or clicks. True when another
        window had it."""
        if lent is None:
            return False
        self._begin_round_hold()
        others = input_lock.acquire_count() != lent + 1
        if others and cursor_rel is not None and self.running and not self.paused:
            self._restore_cursor(cursor_rel)
        return others

    def _run_loop(self) -> None:
        """Plays rounds until stopped. A pause or stop in the middle of a
        round ends that round at its next move or click (_input_gate); after
        a resume the next round first looks whether a piece is still on the
        cursor (and plays or discards it) before opening another crate."""
        while self.running:
            try:
                self._play_rounds()
                return
            except InputInterrupted as why:
                diag.log("DECISION", f"round interrupted ({why}): no more input sent", tag=self.diag_tag)
                if self.running and self._check_hand is None:
                    self._check_hand = self._parked_point()
            finally:
                self._end_round_hold()

    def _play_rounds(self) -> None:
        # Optimized timings for performance
        action_delay = float(self.config.get("jigsaw_action_delay", 0.08))  # Reduced from 0.15
        retry_delay = float(self.config.get("jigsaw_piece_detection_retry_delay", 0.20))  # Reduced from 0.2
        failure_count = 0
        iteration = 0
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _run_loop() started; action_delay={action_delay}s retry_delay={retry_delay}s")
        while self.running:
            # A round that ended early (continue) hands the mouse over here.
            self._end_round_hold()
            if self.paused:
                time.sleep(0.1)
                continue

            if not self.window_manager.is_window_available():
                self._status(T("Game window is no longer available; stopping"))
                self.running = False
                return

            iteration += 1
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] --- iteration {iteration} | crates_done={self.crates_completed} ---")

            if self.step_mode:
                self._debug_update("step_wait", f"Waiting for step (iteration {iteration})")
                self._status(T("Step mode — press Step to run iteration {iteration}", iteration=iteration))
                self._step_event.clear()
                self._step_event.wait()
                if not self.running:
                    return

            # Capture does NOT require the target window to be foreground,
            # so we skip the per-iteration activate that previously starved the global input_lock.
            frame = self.capture_full_window()
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] frame captured shape={frame.shape}")
            if not self._capture_healthy(frame):
                continue
            grid = self.detector.detect_grid(frame)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(
                    f"[JigsawBot W{self.bot_id + 1}] grid_found={grid.grid_found} "
                    f"confidence={grid.confidence:.3f} "
                    f"bounds={grid.grid_bounds} "
                    f"board_mask={bin(grid.board_mask)} "
                    f"filled_cells={sorted(grid.filled_cells or set())}"
                )
            self._debug_update(
                "grid_scan",
                "Detected grid" if grid.grid_found else "Grid not found",
                frame=frame,
                grid_found=grid.grid_found,
                grid_bounds=grid.grid_bounds,
                grid_confidence=grid.confidence,
                board_mask=grid.board_mask,
                filled_cells=sorted(grid.filled_cells or set()),
            )
            if not grid.grid_found:
                failure_count += 1
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] grid not found; failure_count={failure_count}")
                if grid.grid_bounds is None and self.detector.auto_grid():
                    if failure_count == 1:
                        self._status(T("Fish Puzzle window not found in this game window — looking again"))
                elif grid.grid_bounds is None:
                    self._status(T("Fishing Jigsaw grid is not configured or is outside the window"))
                elif failure_count == 1:
                    self._status(T("Puzzle window not found at the configured grid (score "
                                   "{confidence:.2f}) — looking again",
                                   confidence=grid.confidence))
                self._save_debug(frame, "grid_not_found")
                if diag.ENABLED and failure_count in (1, 5, 20):
                    diag.image("jigsaw_grid_not_found", frame, tag=self.diag_tag,
                               note=f"puzzle {self.detector.puzzle}, defined grid "
                                    f"{self.config.get('jigsaw_grid_bounds')}, failure {failure_count}, "
                                    f"score {grid.confidence:.2f}")
                if failure_count >= int(self.config.get("jigsaw_grid_misses_before_pause", 4)):
                    # Not a passing tooltip: the puzzle is closed, moved or
                    # covered. Nothing is clicked until the player looks.
                    failure_count = 0
                    if self.detector.auto_grid():
                        self._pause(T("puzzle window not found in this game window — open the Fish "
                                      "Puzzle window (anywhere but the middle of the screen, where the "
                                      "game's dialogs open) and make sure nothing covers it, then "
                                      "resume"))
                    else:
                        self._pause(T("puzzle window not found at the configured grid — open the "
                                      "Fishing Jigsaw window where the grid was defined (or define the "
                                      "grid again)"))
                    continue
                time.sleep(min(1.5, 0.25 + failure_count * 0.1))
                continue

            failure_count = 0
            if grid.grid_bounds != self._layout_checked_for:
                # The puzzle window was found for the first time, or moved:
                # the Confirm point and the parked cursor must still be
                # clear of its grid and crate slots.
                problem = self._point_layout_problem(grid)
                if problem:
                    self._pause(problem)
                    continue
                self._layout_checked_for = grid.grid_bounds
            if diag.ENABLED and diag.first_pending("jigsaw_board", self.diag_tag):
                marked = frame.copy()
                gx, gy, gw, gh = grid.grid_bounds
                cv2.rectangle(marked, (gx, gy), (gx + gw - 1, gy + gh - 1), (0, 0, 255), 1)
                diag.first("jigsaw_board", marked, tag=self.diag_tag,
                           note=f"grid {grid.grid_bounds} filled {sorted(grid.filled_cells or set())}")
            wanted = self.detector._crate_order(self.config.get("jigsaw_crate_priority", "normal_first"))
            max_detection_retries = int(self.config.get("jigsaw_piece_detection_retries", 3))
            piece = None
            section = wanted[0] if wanted else "normal"
            cursor_rel = None
            slots = None
            crate_opened = False   # this round opened a crate (not a piece still held from the last one)

            if self._finished_by_left_open_place():
                continue
            # From here to the end of the placement or discard, the mouse
            # stays with this window.
            self._begin_round_hold()
            if self._discard_check is not None:
                self._finish_discard_check()
                if not self.running:
                    return
            if self._confirm_clear is None and not self.dry_run and self.confirm_button_pos is not None \
                    and self.crates_completed == 0 and self._first_round:
                # The Confirm area before anything was clicked: clear (a
                # dialog open at the start is rare). Without it a dialog left
                # open could not be noticed until one had been seen coming.
                parked = self._parked_point()
                if parked is not None and self._cursor_over_confirm_area():
                    self._park_cursor(parked)
                self._confirm_clear = self._confirm_area()
                self._keep_clear_scene(force=True)
            self._first_round = False
            if self._foreign_dialog_open():
                # Someone else's dialog over the Confirm button: nothing is
                # clicked in this window until it is gone (or the player is
                # asked). It also hides the discard and crate dialogs: a held
                # piece would count as "could not be discarded".
                self._end_round_hold()
                self._watch_foreign_dialog()
                time.sleep(0.5)
                continue
            if self._confirm_stale_dialog(retry_delay, grid.board_mask):
                continue
            if self._check_hand is not None:
                # The last round ended without knowing whether a piece is still
                # on the cursor (a dialog may have been confirmed late). Opening
                # a crate — or refilling a slot, which clicks the inventory —
                # on top of a held piece is the one thing that must not
                # happen, so look first and play that piece if it is there.
                cursor_rel, self._check_hand = self._check_hand, None
                piece = self._look_for_piece(cursor_rel, max_detection_retries, retry_delay)
                if piece.piece_id is None:
                    piece = None
                elif self._hand_rounds >= 2:
                    # "A piece" is still seen after two rounds of trying to
                    # get rid of it. Either a real piece will not leave the
                    # cursor (the discard dialog never came) or something
                    # colorful is taken for one: there is no telling which,
                    # and opening a crate over a held piece is the one thing
                    # that must not happen. The player has to look.
                    diag.log("DECISION", f"piece still seen on the cursor after {self._hand_rounds} rounds: "
                                         f"pausing instead of opening a crate", tag=self.diag_tag)
                    self._hand_rounds = 0
                    self._check_hand = cursor_rel   # looked at again after the resume
                    self._pause(T("a piece stays on the cursor and could not be placed or discarded — "
                                  "discard it by hand (or move whatever is mistaken for one), then "
                                  "resume"))
                    continue
                else:
                    if time.perf_counter() - self._foreign_seen_at > 5.0:
                        # Someone else's dialog lately (it takes the clicks
                        # meant for the discard): that round does not count
                        self._hand_rounds += 1
                    self._status(T("A piece is still on the cursor; playing it before opening a crate"))
            if not self.running:
                return

            if piece is None:
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] checking crate slots…")
                frame, frame_gray, grid, slots = self._ensure_crates_available(frame, None, grid)
                if not self.running or self.paused:
                    continue
                if not grid.grid_found:
                    continue  # lost during the refill; look again
                available_sections = {section for section in slots.available if section in wanted}
                if grid.board_mask != 0:
                    self._room_checked = False      # looked at again when the next board starts
                elif available_sections and not self._room_checked and not self.dry_run:
                    # A new board: its reward goes into the inventory. With
                    # every page full it would be lost, so nothing is played.
                    room = self._inventory_has_room()
                    if not self.running:
                        return
                    if room is False:
                        self._pause(T("every inventory page is full — make room for the puzzle "
                                      "rewards, then resume"))
                        continue
                    self._room_checked = True
                if not available_sections:
                    self._status(T("No jigsaw crates left in the slot or the inventory; stopping"))
                    if DEBUG_PRINTS or diag.ENABLED:
                        self._dbg(f"[JigsawBot W{self.bot_id + 1}] no crates available; stopping loop")
                    self.running = False
                    return
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] available_sections={sorted(available_sections)}")

            if self._suspect_mask:
                read = grid.board_mask
                if (read & self._suspect_board) != self._suspect_board \
                        or (read & self._suspect_mask) == self._suspect_mask:
                    # Cells filled back then are gone (a new board), or the
                    # suspect cells now read as filled: nothing left to avoid.
                    diag.log("STATE", f"suspect cells {self._suspect_mask:024b} dropped (board {read:024b})",
                             tag=self.diag_tag)
                    self._suspect_mask = 0
                elif (read | self._suspect_mask) == FULL_BOARD_MASK and read != FULL_BOARD_MASK:
                    # Every cell still empty is a suspect one: the board can
                    # only be finished in them. Kept, every piece would be
                    # discarded from here on. A placement that is lost twice
                    # looks exactly like a refused one, so the suspicion may be
                    # wrong; it is given up, and a real refusal is caught again
                    # (and pauses after jigsaw_max_refused_placements).
                    diag.log("DECISION", f"only suspect cells {self._suspect_mask:024b} are left empty "
                                         f"(board {read:024b}): suspicion dropped", tag=self.diag_tag)
                    self._suspect_mask = 0

            if piece is None and grid.board_mask == FULL_BOARD_MASK and not self._full_board_tried:
                # Completed outside the usual path: the last piece's "Place
                # here?" was confirmed as a dialog left open (it was withheld
                # while an invite covered it). Its result dialog is handled
                # now; counted when the board then reads empty.
                self._full_board_tried = True
                diag.log("DECISION", "board reads full at the start of a round: handling it as completed",
                         tag=self.diag_tag)
                # Waiting for its result (up to 13 s) needs no mouse; its OK
                # click takes it (like the result after the last placement)
                self._end_round_hold()
                seen = self._handle_completed_board()
                if not self.running:
                    return
                after = self.detector.detect_grid(self.capture_full_window())
                if seen or (after.grid_found and after.board_mask == 0):
                    self.boards_completed += 1
                    self._full_board_tried = False
                self._end_round_hold()
                continue
            if grid.board_mask != FULL_BOARD_MASK:
                self._full_board_tried = False
            if piece is None and grid.board_mask == FULL_BOARD_MASK:
                # A full board is handled right after the last placement. Read
                # as full here, any piece would be discarded: the result was
                # missed, or the cells read wrong. A crate is not spent on that.
                self._full_board_tried = False
                self._pause(T("the board reads as completely full — finish or close the result dialog")
                            if grid.source == "auto" else
                            T("the board reads as completely full — finish or close the result dialog, or "
                              "re-align the grid with Define Grid"))
                continue

            if piece is None:
                priority = self.config.get("jigsaw_crate_priority", "normal_first")
                crate = self._select_crate_target(slots, priority, grid.board_mask | self._suspect_mask)
                if crate is None:
                    if priority in ("special_when_better", "special_first") and "normal" not in slots.available:
                        # Only special crates are left and their piece has no
                        # room on this board: nothing more can be done.
                        self._status(T("No normal jigsaw crates left and the special piece does not fit; stopping"))
                        self.running = False
                        return
                    self._pause(T("No crate target detected"))
                    continue
                section = crate.section
                self._debug_update(
                    "crate_target",
                    f"{crate.section} at {crate.center}",
                    crate_section=crate.section,
                    crate_center=crate.center,
                )

                self._hand_rounds = 0
                # What the result button's place looks like with no dialog up
                # and the cursor parked as it will be after the last placement.
                if not self.dry_run:
                    self._result_baseline = self._clear_result_baseline()
                cursor_rel = self._open_crate_and_confirm(crate.center, crate.section)
                if not self.running:
                    return
                if self._crate_dialog_seen is not True:
                    # The crate never asked "Open this box?" (its clicks were
                    # lost), so no Yes went out and no piece can be on the
                    # cursor: nothing to look at and nothing to discard. A
                    # "discard" of the world's colors there cost 3 s of right
                    # clicks and waiting (diag 20261122_093507). A dialog that
                    # comes after all is confirmed by the next round's check.
                    if self._crate_dialog_seen is False:
                        # Someone else's dialog over the Confirm button hides
                        # the crate's: those rounds do not count
                        self._on_foreign_yes(self.confirm_button_pos)
                        if time.perf_counter() - self._foreign_seen_at > 5.0:
                            self._no_dialog_rounds += 1
                        # A piece already on the cursor is the other reason a
                        # crate does not open: the window ignores crate clicks
                        # while one is held (servers re-send a piece kept
                        # through a relog). The next round looks for it and
                        # plays it before trying a crate again.
                        self._check_hand = self._current_cursor_relative()
                    self._end_round_hold()
                    if self._crate_dialog_seen is False and self.running and not self.paused \
                            and self._watch_for_late_crate_dialog():
                        # it opened after all, only late: not a crate that did not open
                        self._no_dialog_rounds = max(0, self._no_dialog_rounds - 1)
                    limit = int(self.config.get("jigsaw_max_unopened_crates", 3))
                    if limit > 0 and self._no_dialog_rounds >= limit:
                        self._no_dialog_rounds = 0
                        self._pause(T("the crate did not open (no \"Open this box?\" came) several times "
                                      "in a row — check that nothing covers the puzzle window and the "
                                      "Confirm coordinate, then resume"))
                    time.sleep(action_delay)
                    continue
                self._no_dialog_rounds = 0
                crate_opened = True
                piece = self._look_for_piece(cursor_rel, max_detection_retries, retry_delay)
                if not self.running:
                    return   # stopped mid-round: send nothing further

                if piece.piece_id is None and not self.dry_run and self._dialog_still_up():
                    # The "open crate?" dialog came up after the confirm
                    # click had already been sent, so it is still waiting.
                    # Confirm once more and look again.
                    self._click_lost("crate dialog still open after its Yes")
                    self._click_window_point(self.confirm_button_pos, T("Confirm crate again (no piece seen)"),
                                             guard=lambda: self._own_dialog("crate"))
                    cursor_rel = self._park_cursor(cursor_rel)
                    time.sleep(retry_delay)
                    piece = self._look_for_piece(cursor_rel, max_detection_retries, retry_delay)
                elif piece.piece_id is None and not self.dry_run:
                    # The crate's Yes went through (its dialog is gone), so a
                    # piece is on its way: it may just be late (rig run
                    # 20261201_000114: drawn after the look, discarded as
                    # unknown; a slow client or lag: every piece 1.5 s after
                    # the Yes, and with nothing seen the next crate was
                    # clicked while the piece was still coming, which the
                    # game ignores). Looked for until it comes, as long as
                    # the slowest piece so far took and then some.
                    late_wait = self._late_piece_wait()
                    diag.log("DECISION", f"no known piece at the cursor after the crate (colored "
                                         f"{piece.colored_pixels}): looking for up to {late_wait:.1f} s more",
                             tag=self.diag_tag)
                    piece = self._look_for_late_piece(cursor_rel, late_wait)
                if piece.piece_id is not None and self._crate_yes_at is not None:
                    self._piece_arrivals.append(time.perf_counter() - self._crate_yes_at)
                self._crate_yes_at = None

            if not self.running:
                return
            self._last_detected_piece_id = piece.piece_id
            self._last_detected_figure_index = piece.figure_index
            self._debug_update(
                "piece_detected",
                f"{piece.piece_id or 'unknown'} conf={piece.confidence:.2f}",
                piece_id=piece.piece_id,
                figure_index=piece.figure_index,
                piece_confidence=piece.confidence,
            )

            if piece.piece_id is None:
                if diag.ENABLED and cursor_rel is not None:
                    r = max(10, min(24, int(self.config.get("jigsaw_cursor_capture_roi", 15))))
                    diag.image("jigsaw_unknown_piece", self.capture_window_region(
                        cursor_rel[0] - 3 * r, cursor_rel[1] - 3 * r, 6 * r, 6 * r), tag=self.diag_tag,
                        note=f"area around the cursor {cursor_rel} (detector looks at +-{r}px), "
                             f"confidence {piece.confidence:.2f}")
                self._unknown_streak += 1
                if piece.colored_pixels == 0:
                    # Nothing piece-colored at the cursor at all: no piece is
                    # held, so a right-click and a confirm would only land on
                    # whatever is under them. Look at the hand next round.
                    self._status(T("No piece on the cursor after opening the crate; nothing to discard"))
                elif time.perf_counter() - self._foreign_seen_at < self._FOREIGN_COVERS_FOR:
                    # Someone else's dialog came up a moment ago: what is
                    # colored at the cursor may be that dialog (chaos round 8
                    # replay: a notice's text and OK, discarded as a piece,
                    # then an invite got the discard's Yes). The next round
                    # waits for it to go and looks at the hand again.
                    diag.log("DECISION", "unrecognized colors at the cursor right after someone else's dialog: "
                                         "not discarded, the hand is looked at again", tag=self.diag_tag)
                    self._status(T("Something covers the cursor (another dialog?); looking at the hand again"))
                    self._unknown_streak -= 1     # a covered cursor proves nothing about the pieces
                else:
                    self._status(T("No recognizable piece on the cursor (confidence {confidence:.2f}); "
                                   "discarding",
                                   confidence=piece.confidence))
                    self._discard_piece(cursor_rel, T("unknown piece"), verify=False)
                self._check_hand = cursor_rel
                if self._unknown_streak >= int(self.config.get("jigsaw_max_unknown_pieces", 3)):
                    self._unknown_streak = 0
                    self._pause(T("no piece could be recognized several times in a row — check that "
                                  "the puzzle window is open and not covered, and the Confirm "
                                  "coordinate"))
                self._end_round_hold()
                time.sleep(action_delay)
                continue
            self._unknown_streak = 0
            if crate_opened:
                self._learn_yes_look()

            spec = self._resolve_piece(piece.piece_id, piece.figure_index, section)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(
                    f"[JigsawBot W{self.bot_id + 1}] resolved spec: {spec.piece_id if spec else None} "
                    f"figure_index={spec.figure_index if spec else None} "
                    f"mask={bin(spec.mask) if spec else None}"
                )
            if spec is None:
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] unsupported piece '{piece.piece_id}'; pausing")
                self._pause(T("Unsupported piece '{piece_id}'", piece_id=piece.piece_id))
                continue

            # Store the figure index for _target_for_action to calculate proper click position
            self._last_piece_figure_index = spec.figure_index

            # The board mask cannot change from clicking the crate slot or confirming open —
            # only piece placement mutates it. Reuse the grid we already have.
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] computing decision for spec={spec.piece_id}…")
            # Cells a refused placement aimed at are filled in the game even
            # though they read empty: the solver must not choose them again.
            decide_grid = dc_replace(grid, board_mask=grid.board_mask | self._suspect_mask) \
                if self._suspect_mask else grid
            decision, explanation = self._decide_action(decide_grid, spec)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(
                    f"[JigsawBot W{self.bot_id + 1}] decision: action={decision.action} "
                    f"target={decision.target} reason={decision.reason} "
                    f"chosen_action={explanation.get('chosen_action')} "
                    f"placement_cells={explanation.get('placement_cells', [])}"
                )
            self._debug_update(
                "piece_decision",
                f"{decision.action}: {decision.reason}",
                frame=frame,
                grid_found=grid.grid_found,
                grid_bounds=grid.grid_bounds,
                grid_confidence=grid.confidence,
                board_mask=grid.board_mask,
                filled_cells=sorted(grid.filled_cells or set()),
                decision_action=decision.action,
                decision_target=decision.target,
                decision_reason=decision.reason,
                chosen_action=explanation.get("chosen_action"),
                placement_cells=explanation.get("placement_cells", []),
                decision_candidates=explanation.get("candidates", []),
            )
            completes_board = self._decision_completes_board(
                decide_grid,
                spec,
                decision,
                explanation.get("chosen_action"),
            )
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] completes_board={completes_board}; performing decision…")
            if completes_board and not self.dry_run:
                # The window as it looks before the result dialog is asked
                # for: the dialog is found as what is new on top of this.
                self._result_before = self._gray_window()
            pre_place = None
            if not completes_board and decision.action == "place" and not self.dry_run:
                # The board may be read short (pieces placed while an invite
                # covered the window): kept in case this piece finishes it
                pre_place = self._gray_window()
            if decision.action == "place" and not self.dry_run:
                self._last_pre_place = self._result_before if completes_board else pre_place
            self._perform_decision(decision, cursor_rel)
            placed_ok = False
            if decision.action == "place" and decision.target is not None and not self.dry_run:
                expected = grid.board_mask | (spec.mask >> explanation["chosen_action"])
                self._place_action = (spec, explanation["chosen_action"])
                placed_ok = self._confirm_placement(grid.board_mask, expected, decision, cursor_rel)
                self._placement_seen = placed_ok
                if placed_ok:
                    self._no_answers = 0
                if not placed_ok:
                    completes_board = False
                elif not completes_board and self._board_finished_unexpectedly(grid.board_mask):
                    # Chaos run 2026-12-04: the board was read with cells
                    # missing, the piece really was the last one, and the
                    # result dialog left open looked like someone else's
                    # (a 30 s pause, the board not counted).
                    completes_board = True
                    self._result_before = pre_place
                elif completes_board and not self._last_placement_matched:
                    # "Something changed", not the predicted board: complete
                    # only if the board really reads full now.
                    # An empty board after a well filled one was finished and
                    # already cleared (release tests 2026-12-06: cleared
                    # before the first read, the result left open and taken
                    # for an invite, a pause).
                    check = self._read_board()
                    cleared = check.board_mask == 0 and bin(grid.board_mask).count("1") >= 12
                    completes_board = check.grid_found and (check.board_mask == FULL_BOARD_MASK or cleared)
                    diag.log("DECISION", f"placement not matched exactly: board complete={completes_board}"
                                         f"{' (cleared)' if completes_board and cleared else ''}",
                             tag=self.diag_tag)
            elif decision.action == "place":
                placed_ok = True
            # Counted on the board as read: cells only treated as filled
            # (suspect) are not "the last cells" of a nearly finished board.
            empty_cells = 24 - bin(grid.board_mask).count("1")
            if placed_ok:
                self._discard_streak = 0
            elif decision.action == "discard" and empty_cells <= 4 and not self._suspect_mask:
                pass   # waiting for a piece that fits the last cells: normal play
            else:
                # Few cells left: waiting for the one shape that closes them
                # is normal play (real-client release tests 2026-12-06: two
                # single cells that only one shape closes, 12 skips in a row,
                # a pause on a board read right). Such a skip counts a third:
                # a misread board still pauses, only later; a board read
                # with more cells empty pauses as before.
                near_end = decision.action == "discard" and empty_cells <= 8 and not self._suspect_mask
                self._discard_streak += (1.0 / 3.0) if near_end else 1
                limit = int(self.config.get("jigsaw_max_consecutive_discards", 12))
                if self.running and not self.paused and limit > 0 and self._discard_streak >= limit - 1e-6:
                    self._discard_streak = 0
                    self._pause(T("{limit} pieces in a row were discarded — check that the board is "
                                  "read correctly (grid alignment, nothing covering the puzzle)",
                                  limit=limit))
            # The round's input is done: the other windows get the mouse while
            # this one waits for its result dialog (if any) and its next round.
            self._end_round_hold()
            if crate_opened:
                self.crates_completed += 1
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] crates_completed={self.crates_completed}")
                if self.on_progress_update:
                    self.on_progress_update(self.bot_id, self.crates_completed)
            if completes_board:
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] board complete! handling completion…")
                if self._board_counts(self._handle_completed_board()):
                    self.boards_completed += 1
            time.sleep(action_delay)

    def _capture_healthy(self, frame) -> bool:
        """False (after a short wait) while the window capture shows nothing
        usable — a black or failed frame is no board to act on. Stops the
        worker when that lasts ``_CAPTURE_STOP_AFTER`` seconds. ``frame`` is
        the whole window: black but for the title bar is no picture either."""
        if window_frame_usable(frame):
            if self._capture_bad_since is not None:
                diag.log("STATE", "capture usable again", tag=self.diag_tag)
                self._status(T("Game window visible again — carrying on"))
            self._capture_bad_since = None
            return True
        now = time.perf_counter()
        if self._capture_bad_since is None:
            self._capture_bad_since = now
            diag.log("STATE", "capture shows nothing usable (black or failed): no action", tag=self.diag_tag)
            self._status(T("The game window shows nothing (black or failed capture) — waiting. Restore "
                           "or uncover the window."))
        elif now - self._capture_bad_since >= self._CAPTURE_STOP_AFTER:
            self.stop_reason = "capture_unavailable"
            diag.event("DECISION", "STOP reason=capture_unavailable", kind="stop", tag=self.diag_tag, recent=True)
            self._status(T("The game window could not be seen for {capture_stop_after:.0f} s; stopping",
                           capture_stop_after=self._CAPTURE_STOP_AFTER))
            self.running = False
            return False
        time.sleep(0.25)
        return False

    def _point_layout_problem(self, grid: Optional[JigsawGridResult] = None) -> Optional[str]:
        """The confirm point and the parked cursor point must lie clear of
        the grid, the crate slots and the inventory (see layout_problem), for
        ``grid`` (default: where the puzzle window was found last, else the
        grid defined by hand). Returns what is wrong, or None."""
        if self.dry_run:
            return None
        bounds, slots = None, None
        if grid is not None and grid.grid_found:
            bounds, slots = grid.grid_bounds, grid.crate_slots
        elif self.detector.puzzle is not None and self.detector.auto_grid():
            bounds, slots = self.detector.puzzle.grid, self.detector.puzzle.slots
        if bounds is not None:
            self._layout_checked_for = tuple(bounds)
        elif self.detector.auto_grid() and not self.config.get("jigsaw_grid_bounds"):
            return None     # the puzzle window is not found yet: checked when it is
        try:
            _, _, win_w, win_h = self.window_manager.get_window_rect()
        except Exception:
            diag.exc("layout check: window size", tag=self.diag_tag)
            win_w = win_h = None
        problem = layout_problem(self.config, win_w, win_h, grid_bounds=bounds, crate_slots=slots)
        if problem:
            self._layout_checked_for = None
        return problem.message if problem else None

    def _refuse_overlapping_windows(self) -> bool:
        """Same rule as the fishing bot: a client that can only be read from
        the screen must not overlap another bot's window, or the bot reads
        the other client's board. Returns False after refusing to start."""
        capture = self.capture
        if self.dry_run or not capture.reads_screen_when_covered:
            return True
        peers = capture.overlapping_peers()
        if not peers:
            return True
        with self._hold():
            if self._focus():
                while capture.needs_verification and not capture.window_trusted and self.running:
                    time.sleep(0.1)
                    capture.verify()
        if capture.window_trusted:
            return True
        self.stop_reason = "capture_overlap"
        diag.event("DECISION", "STOP reason=capture_overlap", kind="stop", tag=self.diag_tag, recent=True)
        self._status(T("This game window overlaps {join}, and this client can only be read from the "
                       "screen. Move the game windows apart so none covers another. Not started.",
                       join=', '.join(peers)))
        self.running = False
        return False

    def capture_full_window(self) -> np.ndarray:
        _, _, width, height = self.window_manager.get_window_rect()
        frame = self.capture.grab(0, 0, width, height)
        if frame is None:
            return np.zeros((100, 100, 3), dtype=np.uint8)
        return frame

    def _inventory_rect(self) -> Tuple[int, int, int, int]:
        """Window-relative rectangle (x, y, w, h) of the inventory strip, the
        same one the fishing bot uses: the item grid below the configured
        page tabs, or the fixed right-hand strip without tabs. Positions
        found in a capture of it are relative to its corner."""
        _, _, win_width, win_height = self.window_manager.get_window_rect()
        locator = getattr(self, "_grid_locator", None)
        if locator is None:
            locator = self._grid_locator = inventory_layout.GridLocator()
        rect, source = locator.strip(self.config, win_width, win_height, self.capture.grab,
                                     self._inventory_width, self._inventory_y_offset)
        if locator.grid is not None and abs(locator.grid.scale - self.detector.ui_scale) > 0.01:
            # The game is drawn at another size (display scaling): the puzzle
            # window's pictures and offsets follow the inventory's slot pitch
            diag.log("STATE", f"interface scale {locator.grid.scale:g} (inventory slots of {locator.grid.pitch:g} px)",
                     tag=self.diag_tag)
            self.detector.ui_scale = locator.grid.scale
        if rect != self._inv_rect:
            diag.log("STATE", f"inventory strip rect={rect} (from {source}; was {self._inv_rect}; "
                              f"{locator.last_detail})",
                     tag=self.diag_tag)
            self._inv_rect = rect
        return rect

    def _ui_scale(self) -> float:
        """The interface scale read from the inventory grid (see FishingBot._ui_scale)."""
        grid = getattr(getattr(self, "_grid_locator", None), "grid", None)
        return 1.0 if grid is None or abs(grid.scale - 1.0) < 0.01 else grid.scale

    def capture_inventory_area(self) -> np.ndarray:
        """The inventory strip at 1:1: shrunk back when the game is drawn
        larger (positions in it go through _strip_point)."""
        frame = self.capture.grab(*self._inventory_rect())
        if frame is None:
            return np.zeros((100, 100, 3), dtype=np.uint8)
        scale = self._ui_scale()
        if scale != 1.0:
            h, w = frame.shape[:2]
            frame = cv2.resize(frame, (max(1, int(round(w / scale))), max(1, int(round(h / scale)))),
                               interpolation=cv2.INTER_AREA)
        return frame

    def _strip_point(self, inventory_pos) -> Tuple[int, int]:
        """Window point of a position in the (1:1) inventory strip."""
        strip_x, strip_y, _, _ = self._inv_rect or self._inventory_rect()
        scale = self._ui_scale()
        return (int(round(strip_x + inventory_pos[0] * scale)), int(round(strip_y + inventory_pos[1] * scale)))

    def capture_window_region(self, rel_x: int, rel_y: int, width: int, height: int) -> np.ndarray:
        _, _, win_width, win_height = self.window_manager.get_window_rect()
        x = max(0, min(int(rel_x), max(0, win_width - 1)))
        y = max(0, min(int(rel_y), max(0, win_height - 1)))
        w = max(1, min(int(width), win_width - x))
        h = max(1, min(int(height), win_height - y))
        frame = self.capture.grab(x, y, w, h)
        if frame is None:
            return np.zeros((1, 1, 3), dtype=np.uint8)
        return frame

    def _cursor_position(self) -> Optional[Tuple[int, int]]:
        try:
            pos = self.mouse_backend.position()
            return (int(pos[0]), int(pos[1]))
        except Exception:
            diag.exc(tag=self.diag_tag)
            return None

    def _cursor_at(self, point: Tuple[int, int], tolerance: int = 2) -> bool:
        """Is the shared cursor on this window's ``point`` (in front or not)?"""
        current = self._cursor_position()
        if current is None:
            return False
        left, top, _, _ = self.window_manager.get_window_rect()
        return abs(current[0] - left - point[0]) <= tolerance and abs(current[1] - top - point[1]) <= tolerance

    def _restore_cursor(self, cursor_rel: Tuple[int, int]) -> None:
        """Puts the cursor back where this window's piece was parked.

        The piece sprite follows the cursor. With several windows running,
        another bot may have moved the shared cursor away in the meantime, so
        a capture "around the cursor" would miss the piece and a click "at the
        current position" would land in the other window. No-op when the
        cursor is already there. Must be called with input_lock held."""
        left, top, _, _ = self.window_manager.get_window_rect()
        target = (left + cursor_rel[0], top + cursor_rel[1])
        current = self._cursor_position()
        if current is not None and abs(current[0] - target[0]) <= 2 and abs(current[1] - target[1]) <= 2:
            return
        if not self._focus():
            return
        self.human.move_to(*target)
        # Let the game redraw the piece at the cursor before anyone looks.
        time.sleep(max(0.04, float(self.config.get("timing_cursor_settle", 0.008))))
        self.capture.invalidate()

    def _watch_for_late_crate_dialog(self) -> bool:
        """No "Open this box?" came in time: watch the Confirm area a little
        longer (mouse let go) before the next round clicks a crate again. On
        a client whose dialogs come late and start over at every crate click,
        clicking again just before it shows put it off once more, three
        rounds in a row, and paused the bot (release tests 2026-12-06). A
        dialog that shows is the last round's, confirmed by the next round's
        left-open check. True: a dialog showed."""
        if self.dry_run or self.confirm_button_pos is None or self._confirm_clear is None:
            return False
        grace = max(0.0, float(self.config.get("jigsaw_unopened_crate_grace", 1.5)))
        end = time.perf_counter() + grace
        seen = 0
        while self.running and not self.paused and time.perf_counter() < end:
            diff = dialog_watch.difference(self._confirm_clear,
                                           dialog_watch.read_patch(self._dialog_grab, self.confirm_button_pos))
            # dialog-sized, twice in a row: the world moving behind Confirm
            # (up to ~18) is not a dialog
            seen = seen + 1 if diff is not None and diff >= dialog_watch.DIALOG else 0
            if seen >= 2:
                diag.log("DECISION", f"the crate's dialog came late (Confirm area changed by {diff:.0f}): the "
                                     f"next round answers it", tag=self.diag_tag)
                return True
            time.sleep(0.05)
        return False

    def _late_piece_wait(self) -> float:
        """How much longer to look for a piece that has not shown after the
        crate's Yes: jigsaw_late_piece_wait, or twice the slowest piece seen
        to arrive lately (a slow client or lag), at most 8 s."""
        wait = max(0.0, float(self.config.get("jigsaw_late_piece_wait", 3.0)))
        if self._piece_arrivals:
            wait = max(wait, min(8.0, 2.0 * max(self._piece_arrivals)))
        return wait

    _LATE_LOOK_GAP = 0.25   # s between looks for a late piece while the other windows have the mouse

    def _look_for_late_piece(self, cursor_rel: Optional[Tuple[int, int]], wait: float):
        """Looks for a piece that has not shown after the crate's Yes, for up
        to ``wait`` s (3-8 s: a slow client or lag). Like _look_for_piece
        (a look every _PIECE_POLL) while no other window waits for the mouse;
        when one does, it has the mouse between looks _LATE_LOOK_GAP apart
        (each look brings the cursor, and the piece with it, back first), so
        one laggy client no longer stops every window."""
        deadline = time.perf_counter() + max(0.0, wait)
        looks = lent_s = 0
        with diag.loop("look for late piece", tag=self.diag_tag, columns=("look", "piece", "lent"),
                       cursor=cursor_rel, wait=round(wait, 2)) as lp:
            piece = self._detect_cursor_piece(cursor_rel)
            while piece.piece_id is None and self.running and time.perf_counter() < deadline:
                lent = self._lend_round_hold("waiting for a late piece")
                if lent is None:
                    time.sleep(min(self._PIECE_POLL, max(0.0, deadline - time.perf_counter())))
                else:
                    t = time.perf_counter()
                    time.sleep(min(self._LATE_LOOK_GAP, max(0.0, deadline - t)))
                    self._take_back_round_hold(lent, None)      # the look restores the cursor itself
                    lent_s += time.perf_counter() - t
                looks += 1
                piece = self._detect_cursor_piece(cursor_rel)
                lp.frame(look=looks, piece=piece.piece_id, lent=lent is not None)
            lp.set("result", f"{piece.piece_id} after {looks} looks, mouse lent {lent_s:.2f}s")
        return piece

    def _look_for_piece(self, cursor_rel: Optional[Tuple[int, int]], attempts: int, delay: float):
        """Looks for the piece on the cursor until it shows: it appears a
        moment after the crate was confirmed. Gives up after the time
        ``attempts`` looks ``delay`` apart would take, but looks every
        ``_PIECE_POLL`` meanwhile: a piece that came 10 ms after a look
        otherwise cost the whole ``delay`` with the mouse held."""
        piece = None
        budget = max(0, attempts - 1) * max(0.0, delay)
        poll = min(delay, self._PIECE_POLL) if delay > 0 else 0.0
        deadline = time.perf_counter() + budget
        with diag.loop("look for cursor piece", tag=self.diag_tag, columns=("attempt", "piece", "conf"),
                       cursor=cursor_rel, attempts=attempts) as lp:
            attempt = 0
            while True:
                attempt += 1
                piece = self._detect_cursor_piece(cursor_rel)
                lp.frame(attempt=attempt, piece=piece.piece_id, conf=piece.confidence)
                lp.score("confidence", piece.confidence)
                if piece.piece_id is not None or not self.running:
                    break
                if poll <= 0:
                    if attempt >= attempts:
                        break
                    continue
                if time.perf_counter() + poll > deadline + 1e-3:
                    break
                time.sleep(poll)
            lp.set("result", f"{piece.piece_id if piece else None} conf="
                             f"{piece.confidence if piece else 0:.3f}")
        return piece

    def _detect_cursor_piece(self, cursor_rel: Optional[Tuple[int, int]]):
        if cursor_rel is None:
            # No cursor position: the detector can only tell whether anything
            # piece-colored is in the window at all (never which piece).
            return self.detector.detect_cursor_piece(self.capture_full_window(), None)
        radius = int(self.config.get("jigsaw_cursor_capture_roi", 15))
        radius = max(10, min(24, radius))
        cx, cy = cursor_rel
        x1, y1 = cx - radius, cy - radius
        # Hold the lock across "cursor is in place" + capture so no other
        # window can pull the cursor (and the piece with it) out of the shot.
        with self._hold():
            if not self.dry_run:
                self._restore_cursor(cursor_rel)
            frame = self.capture_window_region(x1, y1, radius * 2, radius * 2)
        local_cursor = (cx - max(0, x1), cy - max(0, y1))
        return self.detector.detect_cursor_piece(frame, local_cursor)

    def _ensure_crates_available(
        self,
        frame: np.ndarray,
        frame_gray: Optional[np.ndarray],
        grid: JigsawGridResult,
    ) -> Tuple[np.ndarray, Optional[np.ndarray], JigsawGridResult, CrateSlotState]:
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _ensure_crates_available: detecting slots…")
        slots = self.detector.detect_crate_slots(frame, grid, gray=frame_gray)
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(
                f"[JigsawBot W{self.bot_id + 1}] slot_state: available={sorted(slots.available)} "
                f"missing={sorted(slots.missing)} confidence={slots.confidence}"
            )
        self._debug_update(
            "slot_state",
            f"available={sorted(slots.available)} missing={sorted(slots.missing)}",
            frame=frame,
            grid_found=grid.grid_found,
            grid_bounds=grid.grid_bounds,
            grid_confidence=grid.confidence,
            board_mask=grid.board_mask,
            filled_cells=sorted(grid.filled_cells or set()),
            slot_centers=slots.centers,
            available_sections=sorted(slots.available),
            missing_sections=sorted(slots.missing),
            slot_confidence=slots.confidence or {},
        )
        # Only crate kinds the configured priority will actually open are worth
        # an inventory search, and each kind is searched for once: flipping
        # through every inventory page each round for a crate the player does
        # not have made the solver crawl.
        wanted = set(self.detector._crate_order(self.config.get("jigsaw_crate_priority", "normal_first")))
        to_refill = {s for s in slots.missing if s in wanted and s not in self._exhausted_sections}
        if not to_refill:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] nothing to refill")
            return frame, frame_gray, grid, slots

        missing_names = ", ".join(sorted(to_refill))
        self._status(T("Missing jigsaw crate slot(s): {missing_names}; searching inventory",
                       missing_names=missing_names))
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] refilling missing: {missing_names}")
        placed_any = self._refill_missing_crates(to_refill, slots.centers)
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] refill complete; placed_any={placed_any}")

        frame = self.capture_full_window()
        frame_gray = None
        grid = self.detector.detect_grid(frame)
        if not grid.grid_found:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] grid lost after refill attempt")
            return frame, frame_gray, grid, CrateSlotState({}, set(), {"normal", "special"}, {})
        slots = self.detector.detect_crate_slots(frame, grid, gray=frame_gray)
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(
                f"[JigsawBot W{self.bot_id + 1}] post-refill slots: available={sorted(slots.available)} "
                f"missing={sorted(slots.missing)}"
            )
        self._debug_update(
            "slot_state_after_refill",
            f"available={sorted(slots.available)} missing={sorted(slots.missing)}",
            frame=frame,
            grid_found=grid.grid_found,
            grid_bounds=grid.grid_bounds,
            grid_confidence=grid.confidence,
            board_mask=grid.board_mask,
            filled_cells=sorted(grid.filled_cells or set()),
            slot_centers=slots.centers,
            available_sections=sorted(slots.available),
            missing_sections=sorted(slots.missing),
            slot_confidence=slots.confidence or {},
        )

        return frame, frame_gray, grid, slots

    def _smart_crate_order(self, slots: CrateSlotState, board: int) -> List[str]:
        """Which crate to open on this board ("special_when_better").

        A special crate always gives the 3x2 piece, a normal one a random
        piece. Special crates are rare, so one is spent only where the 3x2
        piece saves at least ``jigsaw_special_min_gain`` rounds (default 1.0)
        over what normal crates are expected to need from here — or where
        there is no normal crate left and it is the only way to go on."""
        if "special" not in slots.available:
            return ["normal"]
        spec = self.pieces.get("jigsaw_piece_deluxe") or self.pieces.get("special_3x2")
        ranked = self.solver.rank_custom_actions(board, spec.mask, spec.max_offset, limit=1) if spec else []
        if not ranked:
            return ["normal"]                      # the 3x2 piece has no room here
        if "normal" not in slots.available:
            return ["special"]
        expected_normal = getattr(self.solver, "avg_distance", None)
        if expected_normal is None:
            return ["special", "normal"]
        gain = float(expected_normal(board)) - float(ranked[0].expected_rounds)
        if gain >= float(self.config.get("jigsaw_special_min_gain", 1.0)):
            self._status(T("Special crate saves about {gain:.1f} rounds on this board; using it", gain=gain))
            return ["special"]
        return ["normal"]

    def _special_piece_fits(self, board: int) -> bool:
        spec = self.pieces.get("jigsaw_piece_deluxe") or self.pieces.get("special_3x2")
        if spec is None:
            return True
        return bool(self.solver.rank_custom_actions(board, spec.mask, spec.max_offset, limit=1))

    def _select_crate_target(self, slots: CrateSlotState, priority: str,
                             board: Optional[int] = None) -> Optional[CrateTarget]:
        if priority == "special_when_better" and board is not None and self.solver is not None:
            order = self._smart_crate_order(slots, board)
        else:
            order = self.detector._crate_order(priority)
            if "special" in order and board is not None and self.solver is not None \
                    and not self._special_piece_fits(board):
                # A special crate always gives the 3x2 piece: where it has no
                # room it could only be thrown away, and the crate with it.
                order = [s for s in order if s != "special"]
                diag.log("DECISION", f"special crate skipped: the 3x2 piece has no room on {board:024b}",
                         tag=self.diag_tag)
        for section in order:
            if section in slots.available and section in slots.centers:
                confidence = 0.50
                if slots.confidence and section in slots.confidence:
                    confidence = slots.confidence[section]
                return CrateTarget(section, slots.centers[section], confidence)
        return None

    def _refill_missing_crates(self, missing: Set[str], slot_centers: Dict[str, Tuple[int, int]]) -> bool:
        pages = self._configured_inventory_pages()
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _refill_missing_crates: missing={sorted(missing)} pages={[p[0]+1 for p in pages]}")
        if not pages:
            self._status(T("Inventory page coordinates are not configured for jigsaw crate search"))
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] no inventory pages configured; aborting refill")
            return False

        needed = set(missing)
        placed_any = False
        unsearched = []
        for page_idx, page_pos in pages:
            if not self.running or self.paused or not needed:
                break

            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] scanning inventory page {page_idx + 1} for {sorted(needed)}")
            if not self._switch_to_inventory_page(page_idx, page_pos):
                unsearched.append(page_idx + 1)
                continue
            inventory_frame = self.capture_inventory_area()
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] inventory frame shape={inventory_frame.shape}")
            found = self._find_inventory_crates(inventory_frame, needed)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] found in inventory: {list(found.keys())}")
            for section in self.detector._crate_order(self.config.get("jigsaw_crate_priority", "normal_first")):
                if section not in needed or section not in found or section not in slot_centers:
                    continue
                inv_pos = found[section]
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] placing {section}: inv_pos={inv_pos} slot={slot_centers[section]}")
                if self.paused:
                    break
                if self._place_inventory_crate(section, inv_pos, slot_centers[section]):
                    placed_any = True
                    needed.remove(section)
                    if DEBUG_PRINTS or diag.ENABLED:
                        self._dbg(f"[JigsawBot W{self.bot_id + 1}] placed {section}; still needed={sorted(needed)}")
                    time.sleep(float(self.config.get("jigsaw_action_delay", 0.15)))

        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _refill_missing_crates done; placed_any={placed_any} remaining_needed={sorted(needed)}")
        if needed and self.running and not self.paused:
            if unsearched:
                # Not every page could be looked at: no verdict on what is left.
                self._status(T("Inventory page(s) {unsearched} could not be opened (window not in "
                               "front); searching again next round",
                               unsearched=unsearched))
            else:
                # Every configured page was searched: there are none left.
                self._exhausted_sections |= needed
                self._status(T("No {join} jigsaw crate in the inventory", join=', '.join(sorted(needed))))
        return placed_any

    # The fishing bot's empty-slot template and score (FishingBot.
    # _template_border_crop / _EMPTY_SLOT_THRESHOLD), measured on real clients.
    _EMPTY_SLOT_BORDER = 7
    _EMPTY_SLOT_THRESHOLD = 0.55
    _empty_slot_template: Optional[np.ndarray] = None

    @classmethod
    def _load_empty_slot_template(cls) -> Optional[np.ndarray]:
        if cls._empty_slot_template is None:
            path = os.path.join(get_resource_path("assets"), "empty_slot.jpg")
            image = cv2.imread(path) if os.path.exists(path) else None
            if image is None:
                return None
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            b = cls._EMPTY_SLOT_BORDER
            if gray.shape[0] > 2 * b and gray.shape[1] > 2 * b:
                gray = gray[b:-b, b:-b]
            cls._empty_slot_template = gray
        return cls._empty_slot_template

    def _page_has_empty_slot(self) -> Optional[bool]:
        """Whether the inventory page on screen shows an empty slot (None:
        the strip could not be seen, or there is no template to judge by)."""
        template = self._load_empty_slot_template()
        if template is None:
            return None
        try:
            # A minimized window has no room for the strip (negative size).
            x, y, w, h = self._inventory_rect()
            frame = self.capture_inventory_area() if w > 0 and h > 0 else None
        except Exception:
            diag.exc(tag=self.diag_tag)
            return None
        if not frame_usable(frame):
            return None
        gray = cv2.cvtColor(np.ascontiguousarray(frame[:, :, :3]), cv2.COLOR_BGR2GRAY)
        if gray.shape[0] < template.shape[0] or gray.shape[1] < template.shape[1]:
            return None
        try:
            best = float(cv2.matchTemplate(gray, template, cv2.TM_CCOEFF_NORMED).max())
        except Exception:
            diag.exc(tag=self.diag_tag)
            return None
        diag.log("ANALYSIS", f"inventory page {self._current_inv_page + 1}: best empty-slot score "
                             f"{best:.2f} (empty from {self._EMPTY_SLOT_THRESHOLD})", tag=self.diag_tag)
        return best >= self._EMPTY_SLOT_THRESHOLD

    def _inventory_has_room(self) -> Optional[bool]:
        """Before a new board: True when some inventory page has an empty
        slot, False when every configured page was seen full, None when that
        cannot be told (a page not seen, no tabs set): the bot plays on then,
        as before this check existed. The page on screen is looked at first,
        so a page with room costs no clicks."""
        here = self._page_has_empty_slot()
        if here:
            return True
        pages = self._configured_inventory_pages()
        if not pages:
            return None
        self._status(T("Checking that the inventory has room for the puzzle reward"))
        unknown = here is None
        for page_idx, page_pos in pages:
            if not self.running:
                return None
            if not self._switch_to_inventory_page(page_idx, page_pos):
                unknown = True
                continue
            seen = self._page_has_empty_slot()
            if seen:
                return True
            unknown = unknown or seen is None
        if unknown:
            diag.log("DECISION", "no empty inventory slot seen, but not every page could be looked at: "
                                 "playing on", tag=self.diag_tag)
            return None
        diag.log("DECISION", f"every configured inventory page ({len(pages)}) reads as full", tag=self.diag_tag)
        if diag.ENABLED:
            diag.image("jigsaw_inventory_full", self.capture_inventory_area(), tag=self.diag_tag)
        return False

    def _configured_inventory_pages(self) -> List[Tuple[int, Tuple[int, int]]]:
        pages: List[Tuple[int, Tuple[int, int]]] = []
        for page_idx in range(8):
            page_num = page_idx + 1
            point = self._configured_point(f"inv_page_{page_num}_pos")
            if point is not None:
                pages.append((page_idx, point))
        return pages

    def _switch_to_inventory_page(self, page_idx: int, page_pos: Tuple[int, int]) -> bool:
        """Clicks an inventory page tab. False when the click could not be
        sent (window not in front): the page on screen is then another one
        and must not be searched as this page."""
        self._status(T("Searching inventory page {value} for jigsaw crates", value=page_idx + 1))
        self._debug_update("inventory_page", f"page {page_idx + 1}", inventory_page=page_idx + 1)
        if self.dry_run:
            self._current_inv_page = page_idx
            return True
        sent = False
        with self._hold():
            if self._focus():
                # Read after the focus: a minimized window was just restored.
                win_left, win_top, _, _ = self.window_manager.get_window_rect()
                self._glide_to(win_left + page_pos[0], win_top + page_pos[1])
                self._press(switched=self._switched)
                sent = True
        if not sent:
            diag.log("DECISION", f"inventory page {page_idx + 1} tab not clicked (no focus): page not searched",
                     tag=self.diag_tag)
            return False
        self._current_inv_page = page_idx
        time.sleep(float(self.config.get("jigsaw_inventory_page_delay", 0.18)))
        self._wait_for_inventory_page(page_idx + 1)
        return True

    _PAGE_WAIT_TIMEOUT = 2.0

    def _wait_for_inventory_page(self, page_num: int) -> None:
        """After a tab click: waits until that tab is drawn as the active
        one, so a slow machine's previous page is not searched instead. Goes
        on after the timeout, and does nothing when the tabs cannot be read
        (fewer than three configured, or never recognized on this client)."""
        _, _, win_width, win_height = self.window_manager.get_window_rect()
        points = inventory_layout.tab_points(self.config, win_width, win_height)
        if page_num not in points or len(points) < 3 or self._tab_check_off:
            return
        ok, waited, active, detail, looks = inventory_layout.wait_for_tab(
            self.capture.grab, points, win_width, win_height, page_num, lambda: self.running,
            self._PAGE_WAIT_TIMEOUT)
        if ok:
            self._tab_check_seen = True
            self._tab_check_misses = 0
            diag.log("STATE", f"page wait: tab {page_num} active after {waited:.2f}s ({looks} looks; {detail})",
                     tag=self.diag_tag)
            return
        if not self.running:
            return
        self._tab_check_misses += 1
        diag.log("DECISION", f"page wait: TIMEOUT after {waited:.2f}s, tab {page_num} never read as active "
                             f"(last read: {active}; {detail}; {looks} looks): searching the page anyway",
                 tag=self.diag_tag)
        if not self._tab_check_seen and self._tab_check_misses >= 2:
            self._tab_check_off = True
            diag.log("DECISION", "page wait: the active tab was never recognized on this client: "
                                 "not waiting for it any more", tag=self.diag_tag)

    def _find_inventory_crates(self, inventory_frame: np.ndarray, sections: Set[str]) -> Dict[str, Tuple[int, int]]:
        found: Dict[str, Tuple[int, int]] = {}
        if inventory_frame.size == 0:
            return found
        # Matched in color: the normal and the special crate have the same
        # shape and differ in color only, so in grayscale each is a good match
        # for the other and the wrong stack got picked up.
        inventory = np.ascontiguousarray(inventory_frame[:, :, :3])
        threshold = float(self.config.get("jigsaw_inventory_crate_threshold", 0.72))

        def best_match(section: str):
            pos, conf, where = None, -1.0, None
            for _, template, half_w, half_h in self._load_inventory_crate_templates(section):
                th, tw = template.shape[:2]
                if th > inventory.shape[0] or tw > inventory.shape[1]:
                    continue
                try:
                    result = cv2.matchTemplate(inventory, template, cv2.TM_CCOEFF_NORMED)
                    _, max_val, _, max_loc = cv2.minMaxLoc(result)
                except Exception:
                    diag.exc(tag=self.diag_tag)
                    continue
                if max_val > conf:
                    conf = float(max_val)
                    pos = (int(max_loc[0] + half_w), int(max_loc[1] + half_h))
                    where = (max_loc[0], max_loc[1], tw, th)
            return pos, conf, where

        def score_at(section: str, where) -> float:
            """How well the other kind of crate matches at the same place."""
            x, y, w, h = where
            x1, y1 = max(0, x - 4), max(0, y - 4)
            patch = inventory[y1:y + h + 4, x1:x + w + 4]
            best = -1.0
            for _, template, _, _ in self._load_inventory_crate_templates(section):
                th, tw = template.shape[:2]
                if th > patch.shape[0] or tw > patch.shape[1]:
                    continue
                try:
                    best = max(best, float(cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED).max()))
                except Exception:
                    diag.exc(tag=self.diag_tag)
                    continue
            return best

        for section in sections:
            best_pos, best_conf, where = best_match(section)
            if best_pos is None or best_conf <= threshold:
                continue
            other = "special" if section == "normal" else "normal"
            if score_at(other, where) > best_conf:
                continue                       # that is a crate of the other kind
            if best_pos is not None:
                found[section] = best_pos
                self._status(T("Found {section} jigsaw crate in inventory (confidence {best_conf:.2f})",
                               section=section, best_conf=best_conf))
                self._debug_update(
                    "inventory_found",
                    f"{section} at {best_pos} conf={best_conf:.2f}",
                    inventory_found_section=section,
                    inventory_found_pos=best_pos,
                    inventory_found_confidence=best_conf,
                )
        return found

    def _load_inventory_crate_templates(self, section: str) -> List[Tuple[str, np.ndarray, int, int]]:
        if section in self._crate_template_cache:
            return self._crate_template_cache[section]

        configured = self.config.get(f"jigsaw_{section}_crate_inventory_assets", [])
        if isinstance(configured, str):
            configured = [configured]
        filenames = list(configured) + [
            f"jigsaw_{section}_crate_inventory.png",
            f"jigsaw_{section}_crate.png",
            f"Jigsaw_{section}_crate_item.png",
            f"Jigsaw_{section}_crate_item.jpg",
            f"{section.capitalize()}_Crate_item.png",
            f"{section.capitalize()}_Crate_item.jpg",
        ]

        templates: List[Tuple[str, np.ndarray, int, int]] = []
        border = int(self.config.get("jigsaw_inventory_template_border_crop", 0))
        for filename in filenames:
            path = self.detector._find_asset(filename)
            if not path:
                continue
            img = cv2.imread(path, cv2.IMREAD_COLOR)
            if img is None:
                continue
            if border > 0 and img.shape[0] > border * 2 and img.shape[1] > border * 2:
                img = img[border:img.shape[0] - border, border:img.shape[1] - border]
            templates.append((filename, img, img.shape[1] >> 1, img.shape[0] >> 1))

        self._crate_template_cache[section] = templates
        return templates

    def _place_inventory_crate(
        self,
        section: str,
        inventory_pos: Tuple[int, int],
        slot_pos: Tuple[int, int],
    ) -> bool:
        self._status(T("Placing {section} jigsaw crate into its slot", section=section))
        self._debug_update(
            "inventory_place",
            f"{section} inventory={inventory_pos} slot={slot_pos}",
            crate_section=section,
            inventory_found_pos=inventory_pos,
            crate_center=slot_pos,
        )
        if self.dry_run:
            return True
        cursor_settle = float(self.config.get("timing_cursor_settle", 0.008))
        action_delay = float(self.config.get("jigsaw_action_delay", 0.08))
        point = self._strip_point(inventory_pos)
        park = self._parked_point()
        # Coalesce both clicks into a single lock hold so other bots aren't starved
        # by a back-to-back claim/release; activation happens once for both clicks.
        with self._hold():
            if not self._focus():
                return False
            win_left, win_top, _, _ = self.window_manager.get_window_rect()   # after the focus
            inv_x = win_left + point[0]
            inv_y = win_top + point[1]
            slot_x = win_left + slot_pos[0]
            slot_y = win_top + slot_pos[1]
            switched = self._switched
            self._glide_to(inv_x, inv_y)
            self._press(switched=switched)
            self.human.sleep(action_delay * 0.8)
            self._glide_to(slot_x, slot_y)
            self._press()
            if park is not None:
                # Off the slot: a crate still hanging on the cursor there
                # would look exactly like one that sits in the slot.
                self.human.sleep(max(cursor_settle, 0.02))
                self.human.move_to(win_left + park[0], win_top + park[1])
            self.capture.invalidate()
        if park is None:
            return True

        # The crate must have arrived: one that is still on the cursor (the
        # click on the slot was lost) is in neither the slot nor the
        # inventory, and the next click (open crate, confirm) would carry it
        # into the game world.
        for attempt in range(3):
            time.sleep(max(action_delay, 0.05))
            if not self.running:
                return False
            frame = self.capture_full_window()
            grid = self.detector.detect_grid(frame)
            if not grid.grid_found:
                break       # cannot tell: handled like a crate that did not arrive
            if section in self.detector.detect_crate_slots(frame, grid).available:
                return True
            if attempt < 2:
                self._status(T("The {section} crate did not arrive in its slot; clicking the slot again",
                               section=section))
                self._click_window_point(slot_pos, T("Place {section} jigsaw crate (retry)", section=section), park_at=park)
        self._put_crate_back(section, inventory_pos, park)
        return False

    def _put_crate_back(self, section: str, inventory_pos: Tuple[int, int],
                        park: Optional[Tuple[int, int]]) -> None:
        """A crate taken from the inventory did not land in its slot and may
        be on the cursor: put it back where it came from (that place is free
        now), check it is there, and pause either way — the player has to
        see why the slot does not take it."""
        back_point = self._strip_point(inventory_pos)
        self._click_window_point(back_point, T("Put {section} jigsaw crate back into the inventory",
                                               section=section), park_at=park)
        time.sleep(max(float(self.config.get("jigsaw_action_delay", 0.08)), 0.05))
        back = section in self._find_inventory_crates(self.capture_inventory_area(), {section})
        diag.log("DECISION", f"{section} crate did not arrive in its slot: put back into the inventory={back}",
                 tag=self.diag_tag)
        crate = T("normal crate") if section == "normal" else T("special crate") if section == "special" else section
        self._pause(T("the {crate} could not be placed into its slot (put back into the inventory)", crate=crate)
                    if back else
                    T("the {crate} could not be placed into its slot and may still be on the cursor — check "
                      "before resuming", crate=crate))

    def _decide_action(self, grid: JigsawGridResult, spec: PieceSpec) -> Tuple[JigsawActionResult, dict]:
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(
                f"[JigsawBot W{self.bot_id + 1}] _decide_action: spec={spec.piece_id} "
                f"figure_index={spec.figure_index} board_mask={bin(grid.board_mask)}"
            )
        # Ranking is debug-only; skip the 24-iteration np.mean loop on the hot path.
        candidates = self._rank_legal_actions(grid.board_mask, spec) if (self._debug_consumer or DEBUG_PRINTS) else []
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] ranked {len(candidates)} legal actions; top={candidates[:3]}")
        if spec.figure_index is not None:
            state = Jigsaw(grid.board_mask, spec.figure_index, 0)
            action = self.solver.solve(state)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] solver returned action={action} (SKIP={action == SKIP_ACTION})")
            if action == SKIP_ACTION:
                return JigsawActionResult("discard", reason="solver requested skip"), {"candidates": candidates}
            if not state.is_legal(action):
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"[JigsawBot W{self.bot_id + 1}] solver action={action} is not legal; discarding")
                return JigsawActionResult("discard", reason="solver action is not legal"), {
                    "chosen_action": action,
                    "candidates": candidates,
                }
            if self._bbox_fit and self._bbox_blocked(grid.board_mask, self._cells_for_action(action, spec)):
                action = self._best_bbox_action(grid.board_mask, spec)
                if action is None:
                    return JigsawActionResult("discard", reason="no placement with a free bounding box"), {
                        "candidates": candidates}
            target = self._target_for_action(grid, action, spec)
            cells = self._cells_for_action(action, spec)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] placing at target={target} cells={cells}")
            return JigsawActionResult("place", target, f"action={action}"), {
                "chosen_action": action,
                "placement_cells": cells,
                "candidates": candidates,
            }

        action = self._best_special_action(grid.board_mask, spec)
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] special piece best_action={action}")
        if action is None:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] no legal special placement; discarding")
            return JigsawActionResult("discard", reason="no legal special placement"), {"candidates": candidates}
        target = self._target_for_action(grid, action, spec)
        cells = self._cells_for_action(action, spec)
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] special placing at target={target} cells={cells}")
        return JigsawActionResult("place", target, f"special action={action}"), {
            "chosen_action": action,
            "placement_cells": cells,
            "candidates": candidates,
        }

    @staticmethod
    def _cell_bit(cell: int) -> int:
        """The board-mask bit of cell ``row * 6 + col`` (see _cells_for_action)."""
        row, col = divmod(cell, 6)
        return (1 << (N * 6 - 1)) >> (col * N + row)

    @classmethod
    def _mask_cells(cls, mask: int) -> List[int]:
        return [cell for cell in range(N * 6) if mask & cls._cell_bit(cell)]

    @staticmethod
    def _bbox_cells(cells: Iterable[int]) -> List[int]:
        cells = list(cells)
        if not cells:
            return []
        rows = [c // 6 for c in cells]
        cols = [c % 6 for c in cells]
        return [r * 6 + c for r in range(min(rows), max(rows) + 1) for c in range(min(cols), max(cols) + 1)]

    @classmethod
    def _bbox_blocked(cls, board: int, cells: Iterable[int]) -> bool:
        """A cell of the piece's bounding box that is not one of its own
        cells is filled (an L, mirrored L or Z fitted against a neighbour)."""
        cells = list(cells)
        own = set(cells)
        return any(board & cls._cell_bit(c) for c in cls._bbox_cells(cells) if c not in own)

    def _best_bbox_action(self, board: int, spec: PieceSpec) -> Optional[int]:
        """The solver's best move among those this client takes (whole
        bounding box free), or None when skipping ranks better or none fits.
        The solver's values assume the real-cell rule, so this is a close
        approximation, not an exact optimum."""
        for item in self.solver.rank_actions(board, spec.figure_index, include_skip=True):
            if item.is_skip:
                return None
            if not self._bbox_blocked(board, self._cells_for_action(item.action, spec)):
                return item.action
        return None

    def _best_special_action(self, board: int, spec: PieceSpec) -> Optional[int]:
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _best_special_action: spec={spec.piece_id} max_offset={spec.max_offset}")
        ranked = self.solver.rank_custom_actions(board, spec.mask, spec.max_offset, limit=1)
        best_action = ranked[0].action if ranked else None
        if DEBUG_PRINTS:
            score = ranked[0].expected_rounds if ranked else None
            print(f"[JigsawBot W{self.bot_id + 1}] _best_special_action result: action={best_action} score={score}")
        return best_action

    def _rank_legal_actions(self, board: int, spec: PieceSpec, limit: int = 8) -> List[dict]:
        if self.solver is None:
            return []
        if spec.figure_index is not None:
            ranked = self.solver.rank_actions(board, spec.figure_index, limit=limit, include_skip=True)
        else:
            ranked = self.solver.rank_custom_actions(board, spec.mask, spec.max_offset, limit=limit)

        candidates: List[dict] = []
        for item in ranked:
            if item.is_skip:
                offset = None
                fills = 0
                cells: List[int] = []
            else:
                offset = Jigsaw.action_to_offsets(item.action)
                shifted = item.next_board & ~board
                fills = shifted.bit_count()
                cells = self._cells_for_action(item.action, spec)
            candidates.append({
                "action": item.action,
                "offset": offset,
                "score": item.expected_rounds,
                "fills": fills,
                "cells": cells,
                "skip": item.is_skip,
            })
        return candidates

    def _cells_for_action(self, action: int, spec: PieceSpec) -> List[int]:
        shifted = spec.mask >> action
        cells: List[int] = []
        for row in range(N):
            for col in range(6):
                bit_action = col * N + row
                bit = (1 << (N * 6 - 1)) >> bit_action
                if shifted & bit:
                    cells.append(row * 6 + col)
        return cells

    def _perform_decision(self, decision: JigsawActionResult,
                          cursor_rel: Optional[Tuple[int, int]] = None) -> None:
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _perform_decision: action={decision.action} target={decision.target} reason={decision.reason}")
        if decision.action == "place" and decision.target is not None:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] placing piece at {decision.target}")
            self._place_click(decision.target, T("Place jigsaw piece ({reason})", reason=decision.reason), cursor_rel)
            return

        self._discard_piece(cursor_rel, decision.reason)

    def _place_click(self, target: Tuple[int, int], description: str,
                     cursor_rel: Optional[Tuple[int, int]]) -> bool:
        """Clicks the board to place the held piece, and answers the "Place
        the piece here?" dialog some servers ask before they place it (diag
        20261122_005427: every placement waited on that dialog, the bot took
        the missing piece for a lost click and clicked the board again behind
        the dialog). The Confirm area is read with the cursor on the board, so
        the held piece does not cover it. Returns whether the click went out."""
        self._placement_seen = False
        if self._place_dialog is not False:
            self._asked = ("place", time.perf_counter())
        self._last_place_confirmed = False
        self._place_baseline = None
        if self.dry_run or self.confirm_button_pos is None or self._place_dialog is False:
            return self._click_window_point(target, description, park_at=cursor_rel)

        def read_baseline():
            self._place_baseline = self._clean_baseline()

        if not self._click_window_point(target, description, on_target=read_baseline):
            if cursor_rel is not None:
                self._park_cursor(cursor_rel)
            return False
        baseline = self._place_baseline
        timeout = float(self.config.get("jigsaw_dialog_wait_timeout", 0.3))
        if baseline is not None and self._dialog_up_within(baseline, timeout, "place dialog"):
            self._reseed_clear(baseline)
            self._place_dialog = True
            self._learn_setting("jigsaw_place_dialog", True)
            self._last_place_confirmed = self._click_window_point(
                self.confirm_button_pos, T("Confirm placement"), park_at=cursor_rel,
                guard=lambda: self._own_dialog("place"))
            return True
        if baseline is not None and self._place_dialog is True and self.running:
            self._click_lost("no placement dialog after the board click")
        if cursor_rel is not None and self.running:
            self._park_cursor(cursor_rel)
        return True

    def _place_dialog_still_up(self) -> bool:
        """Is the "Place the piece here?" of the last placement click open?"""
        if self.dry_run or self.confirm_button_pos is None or self._place_baseline is None \
                or self._place_dialog is False:
            return False
        # A piece still held (the click was lost) is drawn over the parked
        # point, right on the watched Confirm area: it would look like a dialog.
        watch = self._discard_watch_point()
        if watch is not None:
            self._move_held_piece(watch)
        return dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, self._place_baseline,
                                     what="place dialog")

    def _discard_dialog_ok(self, recognized: bool) -> bool:
        """May the dialog over Confirm get the discard's Yes? It must read as
        the discard dialog (_own_dialog). Before that text is proven, after
        discarding something that was not recognized as a piece and with
        someone else's dialog seen lately, the first dialog that comes is not
        trusted: chaos round 8 replay, a notice over the cursor was taken for
        an unknown piece, the right-click asked nothing, and a party invite
        that came 1 s later got the Yes."""
        if not self._own_dialog("discard"):
            return False
        if recognized or self.dry_run or self._own_texts.get("discard"):
            return True
        if time.perf_counter() - self._foreign_seen_at < self._CALM_FOR:
            diag.log("DECISION", "discard of an unrecognized piece, its dialog's text not proven yet and someone "
                                 "else's dialog seen lately: no Yes", tag=self.diag_tag)
            self._status(T("A dialog came after discarding an unrecognized piece, with other dialogs "
                           "around; not clicking Yes"))
            return False
        return True

    def _discard_piece(self, cursor_rel: Optional[Tuple[int, int]], reason: str,
                       verify: bool = True) -> None:
        """Right-clicks the held piece and confirms the discard dialog.
        ``verify``: check afterwards that the piece left the cursor (pointless
        when no piece could be recognized there in the first place)."""
        self._asked = ("discard", time.perf_counter())
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] discarding piece: {reason}")
        self._status(T("Discarding jigsaw piece: {reason}", reason=reason))
        # The held piece is drawn on top of the dialog. At the parked point
        # (just right of Confirm) a 3x2 piece hides the whole Confirm area and
        # the bigger normal pieces most of it, so the dialog would never be
        # seen there. The area is watched with the piece moved clear of it,
        # the baseline included.
        watch = self._discard_watch_point()
        if watch is not None:
            self._move_held_piece(watch)    # nothing to do when it rests there already
        baseline = self._clean_baseline()
        # Right-clicked where the piece now is: anywhere off the board asks
        # "Discard this piece?", and the watched area stays clear of it.
        at = watch if watch is not None else cursor_rel
        self._right_click_current_position(T("Discard jigsaw piece"), at)
        dialog_up = self._wait_for_dialog(
            baseline, float(self.config.get("jigsaw_discard_dialog_min", 0.0)),
            click_again=lambda: self._right_click_current_position(T("Discard jigsaw piece (again)"), at))
        if not self.running:
            return   # stopped while waiting: leave the dialog alone
        if not dialog_up and not self.dry_run and self.confirm_button_pos is not None:
            # No dialog seen — or the confirm area could not be read at all
            # (no baseline): either way a confirm click now could land in
            # the game world. The piece may still be held: the next round
            # looks at the hand.
            if baseline is None:
                self._status(T("Could not read the Confirm area; not clicking Confirm"))
                diag.log("DECISION", "discard: confirm area unreadable -> confirm not clicked", tag=self.diag_tag)
            else:
                self._status(T("No discard dialog appeared; not clicking Confirm"))
                diag.log("DECISION", "discard: no dialog seen -> confirm not clicked", tag=self.diag_tag)
                self._on_foreign_yes(self.confirm_button_pos)   # notes an invite over it (_foreign_seen_at)
            self._check_hand = cursor_rel
            return
        if not verify and self._dialog_seen_as == "late dialog" and not self._own_texts.get("discard") \
                and not self.dry_run:
            # Nothing recognized was right-clicked: maybe no piece at all, so
            # the right-click asked nothing and what came during the long
            # wait for a late dialog is someone else's. Chaos round 10
            # (2026-12-06): the run's first guild invite came 1.4 s after
            # such a right-click and got the discard's Yes (no foreign dialog
            # seen before, the discard's text not proven yet). No is safe on
            # both: an invite is declined, the game's question leaves the
            # piece in hand for the next round.
            diag.log("DECISION", "dialog came only in the late wait after discarding an unrecognized piece, the "
                                 "discard text not proven: answered No, not Yes", tag=self.diag_tag)
            self._status(T("A dialog came late after discarding an unrecognized piece; answering No, not Yes"))
            self._foreign_seen_at = time.perf_counter()
            self._click_no(park_at=self._parked_point())
            self._check_hand = cursor_rel
            return
        if not self._click_window_point(self.confirm_button_pos, T("Confirm discard"),
                                        park_at=(cursor_rel if verify else None) or self._parked_point(),
                                        guard=lambda: self._discard_dialog_ok(verify)):
            self._check_hand = cursor_rel
            return
        if not verify or cursor_rel is None or self.dry_run or not self.running:
            return
        # A piece that was recognized must be gone now. The game takes it off
        # the cursor only when the server answers, which on a real client
        # was more than 150 ms after the Yes: the piece was still drawn
        # 100 ms after it, and a "confirm again" sent then went out with no
        # dialog up. A left click beside the board with a piece held asks
        # "Discard this piece?" again, and that new dialog then blocked every
        # crate click for 10 s (diag 20261122_002413). So the piece gets time
        # to go, and a second confirm goes out only on a dialog that is
        # really still open. That is checked when this window's next round
        # starts (_finish_discard_check), before anything else is clicked
        # there: waiting for it here held the one mouse ~130 ms per discard
        # while the other windows had nothing to do (diag 20261122_132850).
        timeout = float(self.config.get("jigsaw_discard_gone_timeout", 1.0))
        self._discard_check = (cursor_rel, baseline, watch, time.perf_counter() + timeout)

    def _finish_discard_check(self) -> None:
        """The check _discard_piece left for the start of the next round
        (input_lock held): the discarded piece must have left the cursor; if
        not, the discard dialog is confirmed again only when it is really
        still open, else the hand is looked at (``_check_hand``)."""
        pending, self._discard_check = self._discard_check, None
        if pending is None or self.dry_run or not self.running:
            return
        cursor_rel, baseline, watch, deadline = pending
        while True:
            if self._detect_cursor_piece(cursor_rel).piece_id is None:
                self._prove_text("discard")
                return
            if time.perf_counter() >= deadline:
                break
            time.sleep(self._PIECE_POLL)
            if not self.running:
                return
        # Still held. The watched Confirm area must be clear of the piece to
        # tell whether the dialog is there.
        if watch is not None:
            self._move_held_piece(watch)
        if baseline is not None and dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, baseline):
            self._click_lost("discard dialog still open after its Yes")
            self._status(T("The discard dialog is still open; confirming again"))
            self._click_window_point(self.confirm_button_pos, T("Confirm discard again"), park_at=cursor_rel,
                                     guard=lambda: self._discard_dialog_ok(True))   # only for a recognized piece
        else:
            diag.log("DECISION", "discard: piece still held but no dialog open -> no second confirm "
                                 "(a confirm click now would ask to discard again)", tag=self.diag_tag)
            self._status(T("The piece is still on the cursor after the discard; looking at it again next round"))
            if watch is not None:
                self._park_cursor(cursor_rel)
        self._check_hand = cursor_rel

    # ------------------------------------------------------------ verification

    def _dialog_grab(self, x: int, y: int, w: int, h: int) -> np.ndarray:
        """A fresh (uncached) capture of a window rectangle, for dialog_watch."""
        self.capture.invalidate()
        return self.capture_window_region(x, y, w, h)

    def _confirm_area(self) -> Optional[np.ndarray]:
        """Small grayscale patch around the confirm button (None in dry run)."""
        if self.dry_run or self.confirm_button_pos is None:
            return None
        return dialog_watch.read_patch(self._dialog_grab, self.confirm_button_pos)

    def _clean_baseline(self) -> Optional[np.ndarray]:
        """The Confirm area right before a click that asks for a dialog, the
        picture the dialog wait compares with. A slow client still draws the
        last dialog for a while after its answer (chaos run 2026-12-06: up
        to ~1 s): taken then, the old dialog going away reads as the new one
        coming, its Yes lands on the world (with a piece held: "Discard this
        piece?") and that picture became the "clear" area. So it waits (up
        to jigsaw_stale_dialog_wait) while the area still differs from the
        clear one by a dialog's worth; after that it is taken as it is (a
        dialog really left open is for the checks before a round)."""
        area = self._confirm_area()
        clear = self._confirm_clear
        if area is None or clear is None:
            return area
        deadline = time.perf_counter() + float(self.config.get("jigsaw_stale_dialog_wait", 1.0))
        start = time.perf_counter()
        while self.running:
            drift = dialog_watch.difference(area, clear)
            if drift is None or drift < dialog_watch.DIALOG or time.perf_counter() >= deadline:
                break
            time.sleep(0.03)
            area = self._confirm_area()
        waited = time.perf_counter() - start
        if waited >= 0.03:
            drift = dialog_watch.difference(area, clear)
            diag.log("DECISION", f"a dialog was still drawn over Confirm before the click: waited {waited:.2f}s "
                                 f"(now {drift} from clear)", tag=self.diag_tag)
        return area

    def _dialog_still_up(self) -> bool:
        """Does the confirm button area still differ from how it looked
        before the crate click (a dialog waiting for its confirm)? Without
        that baseline there is no telling: a blind confirm click would land
        in the game world when no dialog is up, so the answer is no."""
        # Compared with the area as last seen with no dialog up: a confirm
        # that was lost leaves its dialog open, and the crate click after it
        # then changes nothing (its own baseline already shows the dialog).
        baseline = self._confirm_clear
        if baseline is None:
            baseline = self._crate_confirm_baseline
        if baseline is None:
            return False
        change = dialog_watch.difference(
            dialog_watch.read_patch(self._dialog_grab, self.confirm_button_pos,
                                    (baseline.shape[1], baseline.shape[0])), baseline)
        # Dialog-sized on every read, not just "changed": the world behind the
        # button shifts the patch by 15-19 for good once something moved
        # there, and a confirm on no dialog is a click into the game world.
        up = dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, baseline,
                                   what=self._YES_LOOK, owner=self.bot_id)
        if up and self._yes_drawn() is False:
            # changed, but no Yes button in it: the world behind Confirm
            # (a second "Yes" there would make the character walk)
            up = False
        diag.log("DECISION", f"no piece after the crate: confirm area change {change} -> dialog "
                             f"{'still up: confirm again' if up else 'not up: no second confirm'}",
                 tag=self.diag_tag)
        return up

    # The look of the Yes dialog ("Open this box?") at the Confirm point, learned
    # from crates that really opened. With it, a dialog left open is known by
    # its look, not only by a dialog-sized change from an old picture of the
    # area: the world behind it had shifted that to 23.6 on the rig (run
    # 20261130_231751, threshold 25), a lost Yes went unnoticed and the
    # "discard" then clicked Yes on that dialog.
    _YES_LOOK = "yes dialog"

    def _learn_yes_look(self) -> None:
        """The crate's dialog was real (a piece came after its Yes): keep its look."""
        if self.dry_run or self.confirm_button_pos is None or not self._crate_dialog_as:
            return
        self._prove_text("crate")
        drift = dialog_watch.confirm(self.confirm_button_pos, self._crate_dialog_as, owner=self.bot_id,
                                     as_what=self._YES_LOOK)
        self._crate_dialog_as = None
        if self._board_candidate is not None:
            if self._board_look is None:
                diag.log("STATE", f"dialog board look learned: {tuple(round(v, 1) for v in self._board_candidate)}",
                         tag=self.diag_tag)
            self._board_look, self._board_candidate = self._board_candidate, None
        if drift is not None and drift >= dialog_watch.SAME_DIALOG / 2:
            diag.log("STATE", f"Yes dialog look at {self.confirm_button_pos} relearned, {drift:.1f} from the last one",
                     tag=self.diag_tag)

    def _confirm_stale_dialog(self, retry_delay: float, board: int = 0) -> bool:
        """A dialog of the jigsaw's own still open before a round (its Yes was
        lost, or it came after the bot gave up waiting for it) is confirmed
        first: it asks for what the bot wanted anyway (open a crate, discard
        or place the piece in hand), and the next round looks at the hand.
        Checked with a piece in hand too: a late "Discard this piece?" left
        open made every discard after it a right-click that asked nothing,
        until "a piece stays on the cursor" paused the bot. True when the
        round is over (confirmed, or paused)."""
        if not self._stale_dialog_up():
            self._stale_dialog_rounds = 0
            return False
        # Twice in a row means it does not go away (or the area changed for
        # good): the player has to look rather than the bot clicking there
        # forever.
        self._stale_dialog_rounds += 1
        if self._stale_dialog_rounds > 2:
            self._stale_dialog_rounds = 0
            self._pause(T("a dialog stays open over the Confirm button (or something covers it) — "
                          "close it by hand, check the Confirm coordinate, then resume"))
            return True
        result_ok = self._result_dialog_left_open()
        diag.log("DECISION", "a dialog is still open before the round: confirming it first"
                 + (f" (the result dialog: its OK at {result_ok})" if result_ok else ""), tag=self.diag_tag)
        self._status(T("A dialog from the last round is still open; confirming it first"))
        held = self._check_hand
        target = result_ok or self.confirm_button_pos
        place = result_ok is None and not self.dry_run and self._own_question_open() == "place"
        sent = self._click_window_point(target,
                                 "Confirm the result dialog left open" if result_ok
                                 else "Confirm the dialog left open",
                                 park_at=held or self._parked_point(),
                                 guard=lambda: not self._on_foreign_yes(target)
                                 and (self._looks_like_result(target) if result_ok is not None
                                      else self._own_dialog(None)))
        if sent and place:
            # Its Yes may finish the board: the result that follows must not
            # be taken for someone else's dialog (_finished_by_left_open_place)
            # The window from before that piece's click (no dialog up): the
            # result is found as what is new on top of it
            self._result_before = self._last_pre_place
            self._left_open_place = (time.perf_counter(), board)
        self._check_hand = held or self._parked_point()
        self._end_round_hold()
        time.sleep(retry_delay)
        return True

    _LEFT_OPEN_SETTLE = 6.0   # s after a late place Yes for the board to show its effect

    def _finished_by_left_open_place(self) -> bool:
        """Did the Yes on a left-open "Place the piece here?" (confirmed by
        _confirm_stale_dialog) finish the board? The round right after it
        watches the board, without holding the mouse, until
        _LEFT_OPEN_SETTLE s after that Yes: read full, or cleared after a
        well filled one, it was finished, and its result is waited for and
        confirmed like any finished board's. Chaos round 8 replay
        (slow-dialog client): that Yes placed the last piece, the board was
        read 4 cells short before the client drew it, and "Puzzle complete!"
        was taken for an invite: 30 s of waiting, then a pause. The result
        wait keeps its own guard against an invite's Yes. True when it looked
        (the round then starts over with a fresh read of the board)."""
        if self._left_open_place is None or self.dry_run:
            return False
        at, before = self._left_open_place
        self._left_open_place = None        # looked at once
        filled = bin(before).count("1")
        deadline = max(at + self._LEFT_OPEN_SETTLE, time.perf_counter() + 0.3)
        grid = None
        while self.running and not self.paused:
            grid = self._read_board()
            if grid.grid_found and (grid.board_mask == FULL_BOARD_MASK or (grid.board_mask == 0 and filled >= 12)):
                break
            if (grid.grid_found and grid.board_mask != before) or time.perf_counter() >= deadline:
                # The piece showed up without finishing the board, or nothing
                # came: the round starts over from a fresh read of the board
                # (the one read before this wait may be stale by now: chaos
                # replay 5, a piece that landed meanwhile was planned around)
                return True
            time.sleep(0.05)
        else:
            return True
        diag.log("DECISION", f"after the left-open place dialog was confirmed the board reads "
                             f"{grid.board_mask:024b} ({filled} cells before): finished by it", tag=self.diag_tag)
        if self._board_counts(self._handle_completed_board()):
            self.boards_completed += 1
        self._end_round_hold()
        return True

    def _on_foreign_yes(self, point) -> bool:
        """Would a click at ``point`` (window-relative) land on the Yes of a
        dialog that is not one of the jigsaw's? Only a point on the Confirm
        button is looked at (the result OK can be there on some layouts);
        with no own dialog learned yet there is nothing to compare with."""
        if self.dry_run or self.confirm_button_pos is None or not self._own_texts:
            return False
        cx, cy = self.confirm_button_pos
        if abs(point[0] - cx) > CONFIRM_PATCH_HALF_W + 10 or abs(point[1] - cy) > 14:
            return False
        mask = self._text_mask()
        if mask is None or np.count_nonzero(mask) < self._TEXT_MIN_PIXELS:
            return False
        known = [m for v in self._own_texts.values() for m in v]
        dist = min(self._text_distance(mask, m) for m in known)
        if dist >= self._SAME_TEXT:
            # The dialog the bot just asked for, of a kind not proven yet, is
            # not foreign: checked before the stamp below, which would make
            # _own_dialog's "no foreign dialog lately" fail right after.
            if self._left_open_unproven_own(mask, known):
                return False
            self._foreign_seen_at = time.perf_counter()
            return True
        return False

    def _foreign_dialog_open(self) -> bool:
        """Is a dialog that is not one of the jigsaw's open over the Confirm
        button (a party or guild invite, a notice)? Its Yes would accept what
        someone else asks, so it is left alone until it goes (invites
        expire); after jigsaw_foreign_dialog_wait seconds the player is asked
        (a pause). Checked before every round; True: nothing to do this round."""
        if self.dry_run or not self._stale_dialog_up():
            self._foreign_since = None
            return False
        foreign_before = self._foreign_seen_at
        result_ok = self._result_dialog_left_open()
        if (result_ok and not self._on_foreign_yes(result_ok)) or self._own_dialog(None):
            self._foreign_since = None
            return False
        if self._answer_no_after_board_click():
            # The game's own question: not someone else's (the rules that
            # look at "a foreign dialog lately" must not count it). Nothing
            # else this round: the next one looks at the hand.
            self._foreign_seen_at = foreign_before
            self._foreign_since = None
            return True
        self._stale_dialog_rounds = 0
        now = time.perf_counter()
        self._foreign_seen_at = now
        if self._foreign_since is None:
            self._foreign_since = now
            self._status(T("A dialog that is not the jigsaw's is open over the Confirm button (an "
                           "invite or a notice?); waiting for it to close"))
        wait = float(self.config.get("jigsaw_foreign_dialog_wait", 30.0))
        if now - self._foreign_since > wait:
            self._foreign_since = None
            self._pause(T("a dialog that is not the jigsaw's (an invite, a notice) has been open over "
                          "the Confirm button for {wait:g} s — answer it by hand, then resume",
                          wait=wait))
        return True

    _FOREIGN_POLL = 0.25        # s between reads while someone else's dialog is open

    _MAX_NO_ANSWERS = 2     # in a row with no placement landing; then waited out (and the player asked)

    def _answer_no_after_board_click(self) -> bool:
        """A question none of the proven texts reads like, found open soon
        after a board click whose piece did not land, with the held piece
        hidden: the game asking about the piece, most often "Discard this
        piece?" before that text is known. Chaos round 9 (2026-12-06, slow
        PC): the server refused a placement, the piece came back, and the
        bot's next board click came out as the discard question; waited out
        as someone else's dialog, it cost a 30 s wait and a pause. Its No is
        answered: the question closes, the piece is drawn again and the next
        round plays it. No is safe on any question (an invite is declined,
        nothing is given away); the hidden piece shows it is the game's (an
        invite or a notice leaves it on the cursor). True: answered."""
        if self.dry_run or self.confirm_button_pos is None or self._confirm_clear is None:
            return False
        kind, at = self._asked
        now = time.perf_counter()
        if kind != "place" or now - at > self._ASKED_RECENT or self._placement_seen \
                or self._no_answers >= self._MAX_NO_ANSWERS:
            return False
        mask = self._text_mask()
        if mask is None or np.count_nonzero(mask) < self._TEXT_MIN_PIXELS:
            return False
        cursor = self._current_cursor_relative()
        piece = self._detect_cursor_piece(cursor) if cursor is not None else None
        if piece is None or piece.piece_id is not None or piece.confidence > self._PIECE_HIDDEN_BELOW:
            diag.log("DECISION", "unknown question after a board click, but the held piece is still drawn "
                                 "(or the cursor is unknown): not the game's, no No on it", tag=self.diag_tag)
            return False
        diag.log("DECISION", f"unknown question {now - at:.1f}s after a board click whose piece did not land, "
                             f"the held piece hidden: the game's own question, answered No", tag=self.diag_tag)
        self._no_answers += 1
        self._status(T("The game asked something the bot does not know after its board click; "
                       "answering No and playing the piece again"))
        if not self._click_no(park_at=cursor, mask=mask):
            return False
        self._check_hand = cursor
        return True

    def _click_no(self, park_at: Optional[Tuple[int, int]], mask: Optional[np.ndarray] = None) -> bool:
        """Clicks the No of the question over the Confirm button (jigsaw_no_offset
        px right of its Yes), only while that question is still open at the
        press: the same message line (``mask``, read now when not given) and
        a question's Yes. No is safe on any question: an invite is declined,
        the game's own leaves the piece where it is. True: clicked."""
        if self.dry_run or self.confirm_button_pos is None or self._confirm_clear is None:
            return False
        offset = int(self.config.get("jigsaw_no_offset", 80))
        if offset <= CONFIRM_PATCH_HALF_W + 10:
            return False    # No would be on the Yes
        if mask is None:
            mask = self._text_mask()
        if mask is None or np.count_nonzero(mask) < self._TEXT_MIN_PIXELS:
            return False
        cx, cy = self.confirm_button_pos

        def same_question() -> bool:
            now_mask = self._text_mask()
            if now_mask is None or np.count_nonzero(now_mask) < self._TEXT_MIN_PIXELS \
                    or self._text_distance(now_mask, mask) >= self._SAME_TEXT:
                return False
            return dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, self._confirm_clear,
                                         what=self._YES_LOOK, owner=self.bot_id)

        return self._click_window_point((cx + offset, cy), T("Answer No"), park_at=park_at, guard=same_question)

    def _watch_foreign_dialog(self) -> None:
        """Waits, without the input lock, while someone else's dialog stays
        open over the Confirm button, so that the other windows play
        meanwhile and a dialog that closes is seen. Chaos run 2026-12-05 (4
        windows): rounds came 7-14 s apart while the input lock went round
        the other windows, so two invites and a notice one after another,
        2-3 s apart, read as one dialog open for 30 s: a pause after one
        crate. Only reads the screen (a read it cannot trust says "still
        up"); the next round checks again under the lock before any click."""
        if self.dry_run or self.confirm_button_pos is None or self._confirm_clear is None:
            return
        wait = float(self.config.get("jigsaw_foreign_dialog_wait", 30.0))
        clear_reads = 0
        while self.running and not self.paused and self._foreign_since is not None:
            if time.perf_counter() - self._foreign_since > wait:
                return      # the next round asks the player
            up = dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, self._confirm_clear,
                                       what=self._YES_LOOK, owner=self.bot_id, reads=1)
            if up and self._reads_as_own_dialog():
                # One of the jigsaw's own dialogs shows (it was open under
                # the other one, its Yes held back): the other one is gone.
                # Every question dialog has the same Yes, so the button
                # alone cannot tell (chaos round 8: a crate dialog under a
                # guild invite kept this wait going after the invite left).
                up = False
            clear_reads = 0 if up else clear_reads + 1
            if clear_reads >= 2:
                diag.log("DECISION", "the dialog that is not the jigsaw's closed: its wait ends",
                         tag=self.diag_tag)
                self._foreign_since = None
                return
            time.sleep(self._FOREIGN_POLL)

    def _reads_as_own_dialog(self) -> bool:
        """Does the message line over the Confirm button read like one of
        the jigsaw's proven dialog texts? (Screen read only, no input.)"""
        if not self._own_texts:
            return False
        mask = self._text_mask()
        if mask is None or np.count_nonzero(mask) < self._TEXT_MIN_PIXELS:
            return False
        known = [m for v in self._own_texts.values() for m in v]
        return min(self._text_distance(mask, m) for m in known) < self._SAME_TEXT

    def _reseed_clear(self, baseline: Optional[np.ndarray]) -> None:
        """A dialog came up over ``baseline`` (the Confirm area right before
        the click that asked for it): the area as it is with no dialog, kept
        for the checks that look for a dialog left open. Only a small drift
        from the clear area known (the world behind it changing) is taken: a
        dialog-sized jump means the picture was not clear. Chaos run
        2026-12-06 (slow PC): the crate's dialog, answered, was still drawn
        when the place click read its baseline; that picture became "clear",
        every dialog after it looked like no dialog, a late "Discard this
        piece?" stayed open unseen and blocked every crate click."""
        if baseline is None:
            return
        if self._confirm_clear is not None:
            drift = dialog_watch.difference(baseline, self._confirm_clear)
            if drift is None or drift >= dialog_watch.DIALOG:
                diag.log("DECISION", f"Confirm area before the click differs from the clear one by {drift}: "
                                     f"a dialog was still drawn there, not taken as clear", tag=self.diag_tag)
                return
        self._confirm_clear = baseline
        self._keep_clear_scene()

    # The world moved behind the Confirm button (the camera or the character):
    # most of the window changed, where a dialog changes one panel.
    _SCENE_SCALE = 4            # the window is kept at 1/4 size
    _SCENE_PIXEL = 30           # gray change of one (small) pixel that counts
    _SCENE_SHARE = 0.4          # share of the window changed: the scene moved, not a dialog

    def _small_scene(self) -> Optional[np.ndarray]:
        gray = self._gray_window()
        if gray is None:
            return None
        k = self._SCENE_SCALE
        return cv2.resize(gray, (max(1, gray.shape[1] // k), max(1, gray.shape[0] // k)),
                          interpolation=cv2.INTER_AREA)

    def _keep_clear_scene(self, force: bool = False) -> None:
        """The whole window as it is while the Confirm area is clear (a dialog
        that is up now changes one panel of it, which does not matter).
        Renewed at most every few seconds: one capture."""
        if self.dry_run:
            return
        now = time.perf_counter()
        if not force and now - self._clear_scene_at < 5.0:
            return
        scene = self._small_scene()
        if scene is not None:
            self._clear_scene, self._clear_scene_at = scene, now

    def _scene_moved(self) -> bool:
        """Did most of the window change since the Confirm area was last seen
        clear? Then what differs at Confirm is the world (the camera turned
        or zoomed, the character moved), not a dialog: real-client release
        tests 2026-12-06, the view changed during a round, the area behind
        Confirm stayed 35 from its clear look, and the bot waited 30 s for a
        "dialog that is not the jigsaw's", clicked "Yes" on the world twice
        and paused. A dialog changes one panel (an invite ~20 % of an
        800x600 window), the world moving most of it."""
        ref = self._clear_scene
        if ref is None:
            return False
        now = self._small_scene()
        if now is None or now.shape != ref.shape:
            return False
        share = float((cv2.absdiff(now, ref) > self._SCENE_PIXEL).mean())
        moved = share >= float(self.config.get("jigsaw_scene_moved_share", self._SCENE_SHARE))
        diag.log("DECISION", f"window changed by {share:.0%} since Confirm was last clear: "
                             f"{'the scene moved, not a dialog' if moved else 'not the whole scene'}",
                 tag=self.diag_tag)
        return moved

    def _board_points(self) -> List[Tuple[int, int]]:
        """Points on a question dialog's board around the Confirm point: left
        of its Yes, and between its message and its buttons."""
        if self.confirm_button_pos is None:
            return []
        cx, cy = self.confirm_button_pos
        return [(int(cx) - 60, int(cy)), (int(cx), int(cy) - 26)]

    def _board_patch_stats(self, point: Tuple[int, int]):
        w, h = dialog_watch.PATCH
        try:
            patch = self._dialog_grab(int(point[0]) - w // 2, int(point[1]) - h // 2, w, h)
        except Exception:
            diag.exc("dialog board patch", tag=self.diag_tag)
            return None
        return dialog_watch.board_stats(patch)

    def _read_board_look(self):
        """The board of the dialog up now (the crate's): the smoothest of the
        board points, if it looks like a board at all (gray, even)."""
        best = None
        for point in self._board_points():
            stats = self._board_patch_stats(point)
            if stats is None or stats[2] > 15.0 or stats[1] > 25.0:
                continue
            if best is None or stats[1] < best[1]:
                best = stats
        return best

    def _board_drawn(self) -> Optional[bool]:
        """Is a dialog's board drawn around the Confirm point (the look
        learned from the crate's dialog)? None: not learned yet."""
        if self.dry_run or self._board_look is None:
            return None
        return any(dialog_watch.board_like(self._board_patch_stats(p), self._board_look)
                   for p in self._board_points())

    def _yes_drawn(self) -> Optional[bool]:
        """Is a Yes button drawn at the Confirm point (the look learned from
        the crate's dialog; every question of the game has the same one)?
        None: not learned yet."""
        if self.dry_run or self.confirm_button_pos is None:
            return None
        return dialog_watch.drawn(self._dialog_grab, self.confirm_button_pos, what=self._YES_LOOK,
                                  owner=self.bot_id)

    def _relearn_clear_after_scene_move(self) -> bool:
        """Something reads as a dialog over Confirm: is it the world behind
        Confirm that changed? No Yes button is drawn there (or, before its
        look is learned, most of the window changed), no proven text of the
        jigsaw's is there and it is not the board's result: then the area as
        it is now is the clear one. True: relearned."""
        mask = self._text_mask()
        if mask is not None and np.count_nonzero(mask) >= self._TEXT_MIN_PIXELS and self._own_texts:
            known = [m for v in self._own_texts.values() for m in v]
            if min(self._text_distance(mask, m) for m in known) < self._SAME_TEXT:
                return False        # one of the jigsaw's own questions: really left open
        if self._board_drawn():
            return False            # a dialog's board is there (the result, a notice, an invite)
        yes = self._yes_drawn()
        if yes is None:
            if not self._scene_moved():
                return False
        elif yes:
            return False            # a question with its Yes there: a dialog
        else:
            diag.log("DECISION", "the change over Confirm has no Yes button in it: not a question",
                     tag=self.diag_tag)
        if self._result_dialog_left_open():
            return False            # the board's result, handled by the round
        area = self._confirm_area()
        if area is None:
            return False
        self._confirm_clear = area
        self._keep_clear_scene(force=True)
        self._stale_settled_at = -1e9
        diag.log("DECISION", "the world behind Confirm changed (scene moved): its look now is the clear one",
                 tag=self.diag_tag)
        return True

    def _stale_dialog_up(self) -> bool:
        """Is a dialog still open over the Confirm button before a crate is
        clicked? The dialog waits only look for a change from the area as it
        was right before their own click, so a dialog that was already open
        then is never seen: the crate click goes into a window blocked by it
        and "no dialog appeared" repeats round after round (diag
        20261122_002413: a "Discard this piece?" stayed open for 10 s). Needs
        the area as last seen with no dialog up; without it there is no
        telling, and the answer is no."""
        if self.dry_run or self.confirm_button_pos is None or self._confirm_clear is None:
            return False
        parked = self._parked_point()
        if parked is not None and self._cursor_over_confirm_area():
            self._park_cursor(parked)   # nothing held now: just off the watched area
        if not dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, self._confirm_clear,
                                     what=self._YES_LOOK, owner=self.bot_id):
            return False
        # Left open, or only still drawn? A slow client draws an answered
        # dialog for up to ~1 s more (chaos run 2026-12-06): taken for one
        # left open, its "Yes" went to the world every round. It counts once
        # it stays (seen staying since the last click: not waited for again).
        now = time.perf_counter()
        if now - self._stale_settled_at < 2.0:
            return True
        deadline = now + float(self.config.get("jigsaw_stale_dialog_wait", 1.0))
        while self.running and time.perf_counter() < deadline:
            time.sleep(0.05)
            if not dialog_watch.still_up(self._dialog_grab, self.confirm_button_pos, self._confirm_clear,
                                         what=self._YES_LOOK, owner=self.bot_id, reads=2):
                diag.log("DECISION", f"dialog over Confirm went away within "
                                     f"{time.perf_counter() - now:.2f}s: only still drawn, not left open",
                         tag=self.diag_tag)
                return False
        if not self.running:
            return False    # stopped while waiting: nothing is decided (or clicked) now
        if self._relearn_clear_after_scene_move():
            return False
        self._stale_settled_at = time.perf_counter()
        return True

    # The message line of a dialog, read above the Confirm point. Every
    # question dialog of the game has the same Yes button: the stale-dialog
    # check confirmed whatever was open there, a guild invite included
    # (chaos run 2026-12-04: the invite was 10 px taller than the jigsaw's
    # dialogs, so the Yes missed it by a pixel row; a party invite with a
    # short name is exactly as tall and would have been accepted).
    _TEXT_BAND = (240, 34)      # px, centred on the window's middle (dialogs are centred)
    _TEXT_ABOVE = 40            # px from the Confirm point up to the band's centre
    _TEXT_LEVEL = 150           # gray level of the (white) text on the dark board
    _TEXT_MIN_PIXELS = 25       # fewer: no text there, no telling
    _SAME_TEXT = 0.35           # Jaccard distance of the text pixels that is still the same line
    _TEXT_SHIFT = 2             # px searched each way

    def _text_mask(self, button: Optional[Tuple[int, int]] = None) -> Optional[np.ndarray]:
        """White pixels of the message line above ``button`` (the Confirm
        point when not given): bright and gray. A held piece (saturated
        colours) can lie in the band during a discard; it does not count."""
        at_confirm = button is None
        button = button or self.confirm_button_pos
        if button is None:
            return None
        win_w = self._window_width()
        cx = win_w // 2 if win_w else button[0] + (40 if at_confirm else 0)
        bw, bh = self._TEXT_BAND
        x, y = int(cx) - bw // 2, int(button[1] - self._TEXT_ABOVE) - bh // 2
        try:
            band = self._dialog_grab(x, y, bw, bh)
        except Exception:
            diag.exc("dialog text band", tag=self.diag_tag)
            return None
        if band is None or band.ndim != 3 or band.shape[0] < bh or band.shape[1] < bw:
            return None
        band = band[..., :3]
        lo, hi = band.min(axis=2), band.max(axis=2)
        return (lo >= self._TEXT_LEVEL) & ((hi.astype(np.int16) - lo) <= 40)

    def _text_distance(self, a: np.ndarray, b: np.ndarray) -> float:
        """Jaccard distance of two text masks, best over small shifts."""
        if a.shape != b.shape:
            return 1.0
        k = self._TEXT_SHIFT
        a_in = a[k:-k, k:-k]
        best = 1.0
        for dy in range(-k, k + 1):
            for dx in range(-k, k + 1):
                bb = b[k + dy:b.shape[0] - k + dy, k + dx:b.shape[1] - k + dx]
                union = np.count_nonzero(a_in | bb)
                if union:
                    best = min(best, np.count_nonzero(a_in ^ bb) / union)
        return best

    def _own_dialog(self, kind: Optional[str]) -> bool:
        """Is the dialog over the Confirm button one of the bot's own? With
        ``kind`` ("crate", "discard", "place"): the dialog that came after
        that click. Without: a dialog found open before a round, own when it
        reads like any of the known ones. A kind's text is known once a
        dialog of it proved to be the jigsaw's (_prove_text: a piece came
        after its Yes, the piece left, the piece landed): taken from the
        first dialog seen, an invite that came up during the very first wait
        would have been learned. Until then, and when there is no text to
        read: True, as before this check."""
        if self.dry_run or self.confirm_button_pos is None:
            return True
        mask = self._text_mask()
        if mask is None or np.count_nonzero(mask) < self._TEXT_MIN_PIXELS:
            return True
        if kind:
            self._last_text[kind] = mask
        known = self._own_texts.get(kind, []) if kind else [m for v in self._own_texts.values() for m in v]
        if kind is None and self._left_open_unproven_own(mask, known):
            return True
        if not known:
            if kind is None:
                # Found open with nothing known yet: not known to be the
                # jigsaw's, so no Yes (waited out like someone else's)
                return False
            # Not proven yet: at least the dialog must still read as it did
            # when it came up after the bot's click (an invite that came up
            # over it since changes the line)
            opened = self._text_on_open
            if opened is None or np.count_nonzero(opened) < self._TEXT_MIN_PIXELS:
                return True
            known = [opened]
        dist = min(self._text_distance(mask, m) for m in known)
        if dist < self._SAME_TEXT:
            return True
        diag.log("DECISION", f"dialog over Confirm is not the jigsaw's {kind or 'own'} dialog "
                             f"(text distance {dist:.2f} >= {self._SAME_TEXT}): no Yes on it", tag=self.diag_tag)
        try:
            diag.first("jigsaw_foreign_dialog", self._dialog_grab(0, 0, *self.window_manager.get_window_rect()[2:4]),
                       tag=self.diag_tag, note=f"{kind}: distance {dist:.2f}")
        except Exception:
            diag.exc("foreign dialog picture", tag=self.diag_tag)
        self._foreign_seen_at = time.perf_counter()
        if kind:
            self._status(T("A dialog that is not the jigsaw's came up over the {kind} dialog; not "
                           "clicking Yes",
                           kind=kind))
        return False

    _ASKED_RECENT = 15.0    # s: a dialog found open this soon after the bot asked for one
    _FOREIGN_COVERS_FOR = 5.0   # s after someone else's dialog: an unknown "piece" may be that dialog
    _CALM_FOR = 30.0        # s without a foreign dialog: no invites around
    _PIECE_HIDDEN_BELOW = 0.3   # cursor piece confidence under which no piece is drawn there

    _OPEN_TEXT_AFTER = 0.1      # s after the cursor left: the game has drawn the dialog without the tooltip
    _OPEN_TEXT_STEP = 0.03      # s between the reads that must agree
    _OPEN_TEXT_SETTLE = 0.3     # s at most until they do

    def _retake_open_text(self, kind: str) -> None:
        """The message line the dialog came up with, read again now that
        the cursor rests on its Yes, while ``kind``'s text is not proven.
        Read when the dialog came up, the cursor was still on what was
        clicked, and that thing's tooltip can lie over the line: diag
        20261213_151033 (GameForge DE, 800x600), the crate's tooltip
        covered "Willst du das verwenden?", gone once the cursor was on Ja,
        the line no longer read the same (distance 0.53), no Yes, and the
        dialog stayed open for good. Called with the cursor just moved
        onto Yes, before the rest there: the line taken is the one two
        reads _OPEN_TEXT_STEP apart agree on, from _OPEN_TEXT_AFTER on (a
        tooltip takes a frame or two to go); an invite that comes up over
        the dialog during the rest still changes it before the Yes (chaos
        round 8 replay). Costs ~0.13 s, only until the text is proven."""
        if self.dry_run or self._text_on_open is None or self._own_texts.get(kind) or not self.running:
            return
        if np.count_nonzero(self._text_on_open) < self._TEXT_MIN_PIXELS:
            return      # no line read when it came up: nothing it is held to (_own_dialog)
        before = self._text_on_open
        time.sleep(self._OPEN_TEXT_AFTER)
        end = time.perf_counter() + self._OPEN_TEXT_SETTLE
        last = self._text_mask()
        while last is not None and self.running and time.perf_counter() < end:
            time.sleep(self._OPEN_TEXT_STEP)
            now = self._text_mask()
            if now is None:
                break
            if self._text_distance(now, last) < self._SAME_TEXT:
                last = now
                break
            last = now
        if last is None:
            return
        if diag.ENABLED \
                and np.count_nonzero(last) >= self._TEXT_MIN_PIXELS:
            dist = self._text_distance(last, before)
            if dist >= self._SAME_TEXT:
                diag.log("DECISION", f"{kind} dialog's message line read again with the cursor on Yes: "
                                     f"{dist:.2f} from its read when it came up (a tooltip over it then?)",
                         tag=self.diag_tag)
        self._text_on_open = last

    def _left_open_unproven_own(self, mask, known) -> bool:
        """A dialog found open that reads like none of the proven texts may
        still be the one the bot just asked for, of a kind not proven yet.
        Chaos run 2026-12-05: a late "Place the piece here?" was left open
        with only the crate's text known, read as someone else's, and the
        bot paused after 30 s. Only the place question, and only with proof
        it is the game's: while asking where to place it, the client stops
        drawing the held piece; an invite or a notice leaves it on the
        cursor. (Round 8: "asked lately, no invite for 30 s" alone took a
        party invite that came 1 s after a discard click for the discard
        dialog, and accepted it.) Also: asked lately, no foreign dialog for
        a while."""
        kind, at = self._asked
        now = time.perf_counter()
        if kind != "place" or self._own_texts.get(kind) or now - at > self._ASKED_RECENT \
                or now - self._foreign_seen_at < self._CALM_FOR or self._placement_seen:
            # (placement seen on the board: no piece in hand, so "the piece
            # is not drawn" proves nothing. An invite at the next round start
            # was taken for a left-open place question and accepted in the
            # sim; on a server without the place question every first
            # placement of a session left that open.)
            return False
        if known and min(self._text_distance(mask, m) for m in known) < self._SAME_TEXT:
            return False   # reads like a proven kind: decided by those
        if self.dry_run:
            return False
        cursor = self._current_cursor_relative()
        piece = self._detect_cursor_piece(cursor) if cursor is not None else None
        if piece is None or piece.piece_id is not None or piece.confidence > self._PIECE_HIDDEN_BELOW:
            diag.log("DECISION", f"dialog found open, unlike the proven texts, after a place click, but the held "
                                 f"piece is still drawn (or the cursor is unknown): not the place question",
                     tag=self.diag_tag)
            return False
        diag.log("DECISION", f"dialog found open, unlike the proven texts, {now - at:.1f}s after a place click, "
                             f"the held piece hidden, no foreign dialog for {self._CALM_FOR:g}s: taken as the "
                             f"place dialog", tag=self.diag_tag)
        self._last_text[kind] = mask
        return True

    def _prove_text(self, kind: str) -> None:
        """The last ``kind`` dialog confirmed was the jigsaw's: its message
        line becomes (one of) the known look(s) of that kind."""
        mask = self._last_text.pop(kind, None)
        if mask is None:
            return
        known = self._own_texts.setdefault(kind, [])
        if any(self._text_distance(mask, m) < self._SAME_TEXT / 3 for m in known):
            return
        if len(known) < 4:
            known.append(mask)
            diag.log("STATE", f"own '{kind}' dialog text known ({np.count_nonzero(mask)} text px, "
                              f"{len(known)} look(s))", tag=self.diag_tag)

    def _cursor_over_confirm_area(self) -> bool:
        """Could the cursor be drawn over the watched Confirm area? Only then
        must it be taken away before the area is read. Resting at the parked
        point or in another window, it is not, and taking it back here cost
        a focus switch and a cursor jump every round (diag 20261122_093507)."""
        current = self._cursor_position()
        if current is None:
            return True
        left, top, _, _ = self.window_manager.get_window_rect()
        cx, cy = self.confirm_button_pos
        x, y = current[0] - left, current[1] - top
        # The cursor sprite reaches ~32 px right and down of its hot spot.
        return cx - CONFIRM_PATCH_HALF_W - 34 <= x <= cx + CONFIRM_PATCH_HALF_W \
            and cy - 8 - 34 <= y <= cy + 8 + 2

    def _dialog_up_within(self, baseline: np.ndarray, timeout: float, what: str,
                          minimum: float = 0.0) -> bool:
        """dialog_watch.wait for the Confirm area, counting only a
        dialog-sized change: the jigsaw never learns the dialog's look, and
        the world behind the button alone moved the patch by up to 15.08 on a
        real client, which passed the old threshold of 15 and sent a Yes onto
        the world (diag 20261122_093507). Real dialogs: 38-45."""
        up = dialog_watch.wait(self._dialog_grab, self.confirm_button_pos, baseline, timeout,
                               lambda: self.running, minimum=minimum, what=what, tag=self.diag_tag,
                               strong_only=True, owner=self.bot_id)
        if up and self._confirm_clear is not None:
            now = dialog_watch.read_patch(self._dialog_grab, self.confirm_button_pos,
                                          (self._confirm_clear.shape[1], self._confirm_clear.shape[0]))
            back = dialog_watch.difference(now, self._confirm_clear)
            if back is not None and back < dialog_watch.CHANGED:
                # The change was a dialog going away (one left open, closed
                # by the game when the click asked again), not one coming:
                # the area looks clear again
                diag.log("DECISION", f"{what}: the Confirm area changed back to clear ({back:.1f}): a dialog "
                                     f"closed, none came up", tag=self.diag_tag)
                up = False
        self._text_on_open = self._text_mask() if up and not self.dry_run else None
        return up

    def _wait_for_dialog(self, baseline: Optional[np.ndarray], minimum: float,
                         click_again: Optional[Callable[[], None]] = None) -> bool:
        """Waits until the confirm-button area changes, i.e. the dialog is up.

        The dialog does not appear a fixed time after the click that asks for
        it — it depends on the client and, with several windows, on the focus
        switch — and a confirm click sent before it is there is simply lost.
        Always waits at least ``minimum``; gives up after the configured
        timeout and lets the caller decide. Returns True when a change was seen.

        ``click_again``: re-sends the click that asks for the dialog when it
        did not come within the usual wait. On a real client the dialog came
        within ~30 ms every time it came at all; the ones that never came were
        clicks the game did not take (diag 20261122_093507), and a 1.8 s
        "late dialog" wait for them held the mouse from the other window."""
        if baseline is None:
            diag.log("DECISION", "dialog wait: no baseline (dry run / no confirm position): fixed delay only",
                     tag=self.diag_tag)
            time.sleep(max(0.0, minimum))
            return False
        # Real client: every dialog that came at all was there within 45 ms
        # (1800 waits, diag 20261122_132850); a lost click cost the full wait.
        timeout = float(self.config.get("jigsaw_dialog_wait_timeout", 0.3))
        self._dialog_seen_as = None
        if self._dialog_up_within(baseline, timeout, "dialog", minimum):
            self._reseed_clear(baseline)   # a dialog came up over it: it was clear
            self._dialog_seen_as = "dialog"
            return True
        if not self.running:
            return False
        # A slow client (12-20 FPS with stalls) drew "Open this box?" up to
        # 1.4 s after the click (chaos run 2026-12-04); given up at 1 s, the
        # next crate click closed it and asked again, late again, round
        # after round.
        late = max(float(self.config.get("jigsaw_late_dialog_wait", 2.0)), 3 * timeout)
        if click_again is not None:
            diag.log("DECISION", f"dialog not up within {timeout:.2f}s: the click was not taken, clicking again",
                     tag=self.diag_tag)
            self._click_lost("no dialog after the click")
            click_again()
            if not self.running:
                return False
        else:
            # Not there yet. A slow client or a busy focus switch can be
            # later than the usual wait; the confirm goes out only on a
            # dialog, so a late one is worth a longer look before the round
            # is given up.
            diag.log("DECISION", f"dialog not up within {timeout:.2f}s: waiting up to {late:.2f}s more",
                     tag=self.diag_tag)
        if self._dialog_up_within(baseline, late, "late dialog"):
            self._reseed_clear(baseline)
            self._dialog_seen_as = "late dialog"
            return True
        return False

    def _await_board(self, expected: int, timeout: float) -> Tuple[Optional[JigsawGridResult], bool]:
        """Reads the board until it shows ``expected`` or ``timeout`` passes.
        Returns (last reading, matched)."""
        deadline = time.perf_counter() + timeout
        grid = None
        with diag.loop("await board", tag=self.diag_tag, columns=("board", "found"),
                       expected=f"{expected:024b}", timeout=timeout) as lp:
            while self.running:
                grid = self._read_board()
                lp.frame(board=format(grid.board_mask, "024b"), found=grid.grid_found)
                if grid.grid_found and grid.board_mask == expected:
                    lp.set("result", "board shows the placement")
                    return grid, True
                if time.perf_counter() >= deadline:
                    break
                time.sleep(0.05)
            lp.set("result", f"not matched; last board "
                             f"{'never read' if grid is None else format(grid.board_mask, '024b')}")
        return grid, False

    def _read_board(self) -> JigsawGridResult:
        """detect_grid from a capture of only the grid and the margin around it
        that the reading looks at: the same result as from the whole window,
        without grabbing and copying the whole window on every poll."""
        _, _, win_w, win_h = self.window_manager.get_window_rect()
        area = self.detector.board_area(win_w, win_h)
        if area is None:
            return self.detector.detect_grid(self.capture_full_window())   # not found; logs why
        frame = self.capture.grab(*area)
        if frame is None:
            return JigsawGridResult(False, None, [], 0, 0.0)   # nothing captured: nothing to read
        if frame.shape[:2] != (area[3], area[2]):
            # Not the rectangle asked for (the window render was smaller than
            # its rectangle): read the whole window as before.
            return self.detector.detect_grid(self.capture_full_window())
        grid = self.detector.detect_grid(frame, origin=(area[0], area[1]), window_size=(win_w, win_h))
        if not grid.grid_found and self.detector.auto_grid():
            # Not at the place it was found: the window may have moved,
            # which only a search of the whole window can tell.
            grid = self.detector.detect_grid(self.capture_full_window())
        return grid

    def _board_finished_unexpectedly(self, before: int) -> bool:
        """After a placement not expected to finish the board: does the board
        read full now, or empty right after a well filled one (cleared for
        the next board)? Then it was finished."""
        after = self._board_after_place
        if after is None:
            return False
        full = after == FULL_BOARD_MASK or (after == 0 and bin(before).count("1") >= 12)
        if full:
            diag.log("DECISION", f"board read {before:024b} before the piece and {after:024b} after it: "
                                 f"finished by this piece", tag=self.diag_tag)
        return full

    def _confirm_placement(self, before: int, expected: int, decision: JigsawActionResult,
                           cursor_rel: Optional[Tuple[int, int]]) -> bool:
        """Makes sure the piece really landed before the next crate is opened.

        Deciding the next move on a board that does not show the last piece
        yet — or opening a crate while the last piece is still on the cursor
        because the click was lost — is what throws the solver out of step
        with the game. Returns False when the placement did not happen (the
        piece is then discarded so the next round starts clean)."""
        timeout = float(self.config.get("jigsaw_place_verify_timeout", 1.0))
        self._last_placement_matched = False
        self._board_after_place = None
        first_sent = self._last_click_sent   # the placement click of _perform_decision
        first_yes = self._last_place_confirmed   # and its dialog's Yes (a retry resets the flag)
        # Reading the board needs neither the mouse nor the focus: the other
        # windows have it until this placement needs input again (a retry or
        # a discard), which is rare; when it landed, the round has no input left.
        lent = self._lend_round_hold("the board shows the placed piece")
        grid, matched = self._await_board(expected, timeout)
        self._board_after_place = grid.board_mask if grid is not None and grid.grid_found else None
        if not matched and diag.ENABLED:
            diag.log("DECISION", f"placement not confirmed: before={before:024b} expected={expected:024b} "
                                 f"now={'?' if grid is None else format(grid.board_mask, '024b')}", tag=self.diag_tag)
            diag.image("jigsaw_placement_not_seen", self.capture_full_window(), tag=self.diag_tag,
                       note=f"decision {decision}")
        if matched:
            self._note_exact_landing(before, expected)
            self._unverified_streak = 0
            self._refused_streak = 0
            self._last_placement_matched = True
            if self._place_dialog is not False and first_sent and not self._last_place_confirmed:
                # Placed on the click alone: this server asks nothing. (A
                # stale frame of a stuttering client can make this wrong:
                # chaos run 2026-12-05. The late "Place the piece here?" is
                # then recognized during the result wait and answered, which
                # learns it back: _confirm_late_place_in_result_wait.)
                self._place_dialog = False
                self._learn_setting("jigsaw_place_dialog", False)
            return True
        if not self.running:
            return False   # stopped while waiting: send nothing further
        if grid is None or not grid.grid_found or grid.board_mask != before:
            # Something changed, just not exactly as predicted (effect still
            # playing, board cleared after completion): the next round reads
            # the board again and works from what is really there.
            if grid is not None and grid.grid_found:
                self._note_landing_shift(before, expected, grid.board_mask)
            self._unverified_streak = 0
            return True

        # The board did not change: what follows looks at the piece and clicks
        self._take_back_round_hold(lent, cursor_rel)
        if self._place_dialog is False:
            # Saved as "no placement dialog", but the piece did not land: the
            # server may ask now. The retry watches for the dialog again.
            self._place_dialog = None
        late_yes_at = None
        if self._place_dialog_still_up():
            # The "Place the piece here?" came later than its wait: it is
            # answered, not clicked through (a board click behind it does nothing).
            if self._last_place_confirmed:
                self._click_lost("placement dialog still open after its Yes")
            self._status(T("The placement dialog is still open; confirming it"))
            retry_sent = self._click_window_point(self.confirm_button_pos, T("Confirm placement (late dialog)"),
                                                  park_at=cursor_rel, guard=lambda: self._own_dialog("place"))
            if retry_sent:
                late_yes_at = time.perf_counter()
            self._place_dialog = True
            self._learn_setting("jigsaw_place_dialog", True)
        else:
            self._status(T("Placement did not show up on the board; clicking again"))
            retry_sent = self._place_click(decision.target, T("Place jigsaw piece (retry)"), cursor_rel)
        grid, matched = self._await_board(expected, timeout)
        self._board_after_place = grid.board_mask if grid is not None and grid.grid_found else None
        self._last_placement_matched = matched
        if matched:
            self._note_exact_landing(before, expected)
        elif grid is not None and grid.grid_found and grid.board_mask != before:
            self._note_landing_shift(before, expected, grid.board_mask)
        if matched or grid is None or not grid.grid_found or grid.board_mask != before:
            self._unverified_streak = 0
            return True

        piece = self._detect_cursor_piece(cursor_rel)
        yes_at = late_yes_at or (time.perf_counter() if first_yes or self._last_place_confirmed else None)
        if yes_at is not None and piece.piece_id is None:
            # A place Yes went out and the piece is not seen: on a slow client
            # or a laggy line the board shows it (and a finished board its
            # result) later than the wait above. The next round looks
            # (_finished_by_left_open_place). Chaos round 8 replays: the
            # result came 4 s after a late dialog's Yes, and after a Yes
            # under lag, and was taken for an invite both times.
            self._result_before = self._last_pre_place
            self._left_open_place = (yes_at, before)
        if not (first_sent and retry_sent):
            # A placement click was never sent (the window was not in front):
            # the game had nothing to refuse, so no cell is suspect. The piece
            # is most likely still held — also when it was not recognized just
            # now (the cursor may not have been brought back without the
            # focus) — so the next round looks at the hand before opening a crate.
            diag.log("DECISION", f"placement not seen, but the click was not sent (first={first_sent}, "
                                 f"retry={retry_sent}, piece seen={piece.piece_id}): no cell marked suspect, "
                                 f"hand checked next round", tag=self.diag_tag)
            self._check_hand = cursor_rel
            return False
        if piece.piece_id is not None:
            regripped = self._grip_retry(grid, before, expected, decision, cursor_rel)
            if regripped is not None:
                return regripped
            replaced = self._uncorrected_retry(grid, before, expected, decision, cursor_rel)
            if replaced is not None:
                return replaced
        if piece.piece_id is not None and self._bbox_refusal(before, expected, cursor_rel):
            return False
        if piece.piece_id is not None:
            # The game refused: at least one of the target cells is filled
            # although it reads empty. Those cells are avoided from now on.
            self._suspect_mask |= expected & ~before
            self._suspect_board = before
            self._refused_streak += 1
            diag.log("DECISION", f"placement refused ({self._refused_streak} in a row): cells "
                                 f"{expected & ~before:024b} now treated as filled", tag=self.diag_tag)
            self._discard_piece(cursor_rel, T("the game did not accept the placement"))
            self._check_hand = cursor_rel
            limit = int(self.config.get("jigsaw_max_refused_placements", 2))
            if limit > 0 and self._refused_streak >= limit:
                self._refused_streak = 0
                self._pause(T("the game refused placements on cells that read as empty — check that nothing "
                              "covers the puzzle")
                            if self.detector.puzzle is not None and self.detector.auto_grid() else
                            T("the game refused placements on cells that read as empty — check that nothing "
                              "covers the puzzle, or re-align the grid with Define Grid"))
            return False
        # No piece in hand and no change on the board: the piece went somewhere
        # the detector cannot see. Repeatedly => the grid is probably misaligned.
        self._unverified_streak += 1
        if self._unverified_streak >= 3:
            self._unverified_streak = 0
            self._pause(T("placed pieces do not show up on the board — check that nothing covers the puzzle "
                          "window")
                        if self.detector.puzzle is not None and self.detector.auto_grid() else
                        T("placed pieces do not show up on the board — re-align the grid with Define Grid"))
        return False

    _SHIFT_CONFIRMATIONS = 2   # same shifted landing in a row before the aim is corrected
    _SHIFT_MAX = 2             # cells the learned correction may reach per axis

    @staticmethod
    def _size_of(cells: List[int]) -> Tuple[int, int]:
        rows = [c // 6 for c in cells]
        cols = [c % 6 for c in cells]
        return (max(cols) - min(cols) + 1, max(rows) - min(rows) + 1)

    def _note_exact_landing(self, before: int, expected: int) -> None:
        """A piece landed where it was aimed: the shifts seen for its size
        were not the rule. A bounding box with a filled cell that was
        accepted shows this client judges real cells."""
        self._prove_text("place")     # its "Place the piece here?" (if any) was the jigsaw's
        cells = self._mask_cells(expected & ~before)
        if not cells:
            return
        size = self._size_of(cells)
        self._landing_shift_seen.pop(size, None)
        if size[0] == 3 and 1 <= min(c % 6 for c in cells) <= 2:
            self._grip_proven.add(size)    # landed as aimed away from the edges: its grip is right
        if not self._bbox_disproven and self._bbox_blocked(before, cells):
            self._bbox_disproven = True
            if self._bbox_fit:
                self._bbox_fit = False
            diag.log("DECISION", "a piece was accepted with a filled cell in its bounding box: this client "
                                 "judges the real cells", tag=self.diag_tag)

    def _note_landing_shift(self, before: int, expected: int, now: int) -> None:
        """The board changed, not as predicted. When the new cells are the
        aimed ones moved by one cell (some clients place a 3-wide piece one
        column right of where it is drawn), that is noted for the piece's
        size; the same shift twice in a row corrects the aim for that size."""
        want = self._mask_cells(expected & ~before)
        got = set(self._mask_cells(now & ~before))
        if not want or len(got) != len(want) or now & before != before:
            return
        shift = None
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if (dc, dr) == (0, 0):
                    continue
                moved = set()
                for cell in want:
                    r, c = cell // 6 + dr, cell % 6 + dc
                    if not (0 <= r < N and 0 <= c < 6):
                        break
                    moved.add(r * 6 + c)
                else:
                    if moved == got:
                        shift = (dc, dr)
        if shift is None:
            return
        size = self._size_of(want)
        seen = self._landing_shift_seen.setdefault(size, [])
        seen.append(shift)
        del seen[:-self._SHIFT_CONFIRMATIONS]
        diag.log("DECISION", f"piece of size {size[0]}x{size[1]} landed shifted by {shift} (cols, rows) from "
                             f"where it was aimed ({len(seen)} in a row)", tag=self.diag_tag)
        # A 3-wide piece one column off exactly as the other grip puts it
        # (_grip_retry: aimed by the middle column it goes one right on a
        # server that grips by the left one, and the reverse once corrected)
        # is corrected at once: waiting for a second one cost a whole board
        # on a top-left-grip rig client (run 20261204_161959).
        old = self._landing_correction.get(size, (0, 0))
        other_grip = (1 if old[0] == 0 else -1, 0)
        at_once = size[0] == 3 and shift == other_grip and size not in self._grip_proven
        # Landed just where the plain aim puts it: the correction (saved by
        # an earlier run, maybe on another server) is wrong here. Dropped at
        # once, not after a second spoiled landing.
        undone = old != (0, 0) and shift == (-old[0], -old[1])
        if not (at_once or undone) and (len(seen) < self._SHIFT_CONFIRMATIONS or len(set(seen)) != 1):
            return
        new = (max(-self._SHIFT_MAX, min(self._SHIFT_MAX, old[0] + shift[0])),
               max(-self._SHIFT_MAX, min(self._SHIFT_MAX, old[1] + shift[1])))
        self._set_landing_correction(size, new)
        self._landing_shift_seen.pop(size, None)
        if new == (0, 0):
            diag.log("DECISION", f"aim correction {old} for {size[0]}x{size[1]} pieces dropped: they land where "
                                 f"aimed on this server", tag=self.diag_tag)
            self._status(T("Pieces of size {size}x{size2} land where aimed on this server; aim "
                           "correction dropped",
                           size=size[0], size2=size[1]))
            return
        diag.log("DECISION", f"aim for {size[0]}x{size[1]} pieces corrected by {new} cells: this client "
                             f"places them shifted", tag=self.diag_tag)
        self._status(T("Pieces of size {size}x{size2} land shifted on this client; correcting the aim",
                       size=size[0], size2=size[1]))

    def _grip_retry(self, grid: Optional[JigsawGridResult], before: int, expected: int,
                    decision: JigsawActionResult, cursor_rel: Optional[Tuple[int, int]]) -> Optional[bool]:
        """A 3-wide piece (Z, special) aimed at column 1 or 2 was refused and
        is still held. Servers grip these pieces either by the middle column
        (the aim's default) or by the left one; gripped the other way, the
        piece went one column off, onto a filled cell. When that explains the
        refusal, the piece is placed again with the other grip; when it then
        lands as aimed, that grip is kept for pieces of this size. Against an
        edge the grip does not matter (_edge_grip), so only columns 1 and 2
        get here. Returns None when not tried or nothing changed (the caller
        goes on as for any refusal), else what _confirm_placement returns."""
        cells = self._mask_cells(expected & ~before)
        if not cells or grid is None or grid.grid_bounds is None or decision.target is None:
            return None
        size = self._size_of(cells)
        min_col = min(c % 6 for c in cells)
        if size[0] != 3 or not 1 <= min_col <= 2 or size in self._grip_proven:
            return None
        gx, _, gw, _ = grid.grid_bounds
        cw = gw / 6.0
        grip = int((decision.target[0] - gx) // cw) - min_col     # the grip the aim assumed
        if grip not in (0, 1):
            return None
        other = 1 - grip
        dc = grip - other            # where the piece went if the server grips it the other way
        moved = 0
        for cell in cells:
            col = cell % 6 + dc
            if not 0 <= col < 6:
                return None
            moved |= self._cell_bit(cell - cell % 6 + col)
        if not moved & before:
            return None              # that would have fit: the grip does not explain the refusal
        point = (int(round(gx + (min_col + other + 0.5) * cw)), decision.target[1])
        diag.log("DECISION", f"{size[0]}x{size[1]} piece refused at column {min_col}: gripped by column "
                             f"{other} instead of {grip} it would have gone onto a filled cell; placing it "
                             f"again with that grip at {point}", tag=self.diag_tag)
        self._status(T("The piece did not fit; trying the other way this game holds it"))
        if not self._place_click(point, T("Place jigsaw piece (other grip)"), cursor_rel):
            return None
        timeout = float(self.config.get("jigsaw_place_verify_timeout", 1.0))
        now, matched = self._await_board(expected, timeout)
        if matched:
            old = self._landing_correction.get(size, (0, 0))
            new = (old[0] + dc, old[1])
            self._set_landing_correction(size, new)
            diag.log("DECISION", f"{size[0]}x{size[1]} piece landed with the other grip: aim corrected by "
                                 f"{new} cells from now on", tag=self.diag_tag)
            self._status(T("Pieces of size {size}x{size2} are held differently on this client; aim "
                           "corrected",
                           size=size[0], size2=size[1]))
            self._note_exact_landing(before, expected)
            self._unverified_streak = 0
            self._refused_streak = 0
            self._last_placement_matched = True
            return True
        if now is not None and now.grid_found and now.board_mask != before:
            self._note_landing_shift(before, expected, now.board_mask)
            self._unverified_streak = 0
            return True
        return None

    def _uncorrected_retry(self, grid: Optional[JigsawGridResult], before: int, expected: int,
                           decision: JigsawActionResult, cursor_rel: Optional[Tuple[int, int]]) -> Optional[bool]:
        """A placement aimed with an aim correction was refused and the
        piece is still held. The correction may have been saved on another
        server (players move between servers): the piece is placed again
        with the plain aim, and when it lands as aimed there, the correction
        is dropped for every window and in the settings. Returns None when
        not tried or nothing changed, else what _confirm_placement returns."""
        cells = self._mask_cells(expected & ~before)
        if not cells or grid is None or not grid.grid_found or self._place_action is None:
            return None
        size = self._size_of(cells)
        old = self._landing_correction.get(size)
        if old is None:
            return None
        spec, action = self._place_action
        point = self._target_for_action(grid, action, spec, corrected=False)
        if point is None or point == decision.target:
            return None
        diag.log("DECISION", f"{size[0]}x{size[1]} piece refused with the aim corrected by {old}: placing it "
                             f"again with the plain aim at {point}", tag=self.diag_tag)
        self._status(T("The piece did not fit; trying the plain aim (the saved one may be from another server)"))
        if not self._place_click(point, T("Place jigsaw piece (plain aim)"), cursor_rel):
            return None
        timeout = float(self.config.get("jigsaw_place_verify_timeout", 1.0))
        now, matched = self._await_board(expected, timeout)
        if now is not None and now.grid_found:
            self._board_after_place = now.board_mask
        if matched:
            self._set_landing_correction(size, None)
            diag.log("DECISION", f"{size[0]}x{size[1]} piece landed with the plain aim: correction {old} "
                                 f"dropped", tag=self.diag_tag)
            self._status(T("Pieces of size {size}x{size2} land where aimed on this server; aim "
                           "correction dropped",
                           size=size[0], size2=size[1]))
            self._note_exact_landing(before, expected)
            self._unverified_streak = 0
            self._refused_streak = 0
            self._last_placement_matched = True
            return True
        if now is not None and now.grid_found and now.board_mask != before:
            self._note_landing_shift(before, expected, now.board_mask)
            self._unverified_streak = 0
            return True
        return None

    def _bbox_refusal(self, before: int, expected: int, cursor_rel: Optional[Tuple[int, int]]) -> bool:
        """A placement was refused with the piece still on the cursor. On
        some clients an L, mirrored L or Z is only taken when its whole
        bounding box is free, although the server needs only its own cells.
        When the refused piece's box had a filled cell (and no piece was ever
        accepted like that), that is taken as the reason: the bot plays the
        held piece again with that rule instead of discarding it and marking
        cells that are really empty as filled. Returns True when handled."""
        cells = self._mask_cells(expected & ~before)
        if self._bbox_disproven or self._bbox_fit or not cells or not self._bbox_blocked(before, cells):
            return False   # (already playing by that rule: something else is wrong)
        self._refused_streak += 1
        self._bbox_fit = True
        diag.log("DECISION", f"placement refused with a filled cell in the piece's bounding box "
                             f"({self._refused_streak} refused in a row): this client wants the whole box "
                             f"free; playing the held piece again with that rule", tag=self.diag_tag)
        self._status(T("This game client only takes a piece whose whole box is free; adjusting"))
        self._check_hand = cursor_rel
        return True

    # Where the game holds each piece, in cells from the piece's top-left
    # corner: it draws the piece at that offset from the cursor and, on the
    # click, snaps the piece's top-left corner to the nearest cell. Measured
    # on a real client (recordings of diags 20261122_002413/005427/010555):
    # the cursor sits on the center of the top-left cell, except for the
    # line of 3 (middle cell) and the Z (1.25 cells in, top row). Clicking
    # the middle of the piece's outline instead put the Z half a cell too
    # low: the game snapped it a row down, "the piece does not fit there",
    # every time; the 2x2 pieces sat right on a snapping boundary. The
    # special 3x2 piece is held like the Z: the same cursor offset in every
    # client implementation read (2026-11-25), though not measured in game.
    _HOTSPOTS = {0: (0.5, 0.5), 1: (0.5, 1.5), 2: (0.5, 0.5), 3: (0.5, 0.5), 4: (0.5, 0.5), 5: (1.25, 0.5)}

    def _piece_hotspot(self, spec: Optional[PieceSpec], width: int, height: int) -> Tuple[float, float]:
        if spec is not None and spec.figure_index in self._HOTSPOTS:
            return self._HOTSPOTS[spec.figure_index]
        if (width, height) == (3, 2):
            return self._HOTSPOTS[5]      # the special 3x2 piece: held like the Z
        return (width / 2.0, height / 2.0)

    @staticmethod
    def _edge_grip(hx: float, hy: float, size: Tuple[int, int],
                   min_col: int, max_col: int, min_row: int, max_row: int) -> Tuple[float, float]:
        """Aim at the piece's edge cell when it goes against the board's edge.

        A client takes the cell under the cursor, steps back by the cell the
        piece is gripped at, then pushes the piece's box back inside the
        board. The grip differs between servers: the line of 3 is gripped by
        its middle row on most, by its top row on others (player video
        2026-12-04: aimed at rows 0-2 it landed on rows 1-3, "the piece does
        not fit there", every time it belonged in the top rows). Against an
        edge, a click on the piece's own edge cell lands right whatever the
        grip, because the push back puts it there. A line of 3 always touches
        the top or the bottom edge, so it never depends on the grip.

        Not done for the right edge of a 3-wide piece: the stock picker
        judges a 3-wide piece by 2 columns from the cursor, and clicking its
        last column puts it one column too far right there."""
        if size[0] > 1 and min_col == 0:
            hx = 0.5
        elif 1 < size[0] < 3 and max_col == 5:
            hx = size[0] - 0.5
        if size[1] > 1 and min_row == 0:
            hy = 0.5
        elif size[1] > 1 and max_row == 3:
            hy = size[1] - 0.5
        return hx, hy

    def _target_for_action(self, grid: JigsawGridResult, action: int, spec: Optional[PieceSpec] = None,
                           corrected: bool = True) -> Optional[Tuple[int, int]]:
        """Window point to click for a placement: where the cursor holds the
        piece (_HOTSPOTS) with the piece's top-left corner on the top-left
        target cell, moved by the learned aim correction unless not
        ``corrected``."""
        if spec is None:
            x, y = Jigsaw.action_to_offsets(action)
            idx = y * 6 + x
            if 0 <= idx < len(grid.cell_centers):
                return grid.cell_centers[idx]
            return None
        cells = self._cells_for_action(action, spec)
        if not cells:
            return None
        rows = [cell // 6 for cell in cells]
        cols = [cell % 6 for cell in cells]
        min_col, max_col = min(cols), max(cols)
        min_row, max_row = min(rows), max(rows)

        if grid.grid_bounds is not None:
            gx, gy, gw, gh = grid.grid_bounds
            size = (max_col - min_col + 1, max_row - min_row + 1)
            hx, hy = self._piece_hotspot(spec, *size)
            shift = self._landing_correction.get(size) if corrected else None
            if shift:
                # This client lands pieces of this size shifted: aim that
                # much the other way, at the middle of a cell (a client that
                # snaps by the cell under the cursor is the usual cause), and
                # never off the board.
                hx = min(max(math.floor(hx - shift[0]) + 0.5, 0.5 - min_col), 5.5 - min_col)
                hy = min(max(math.floor(hy - shift[1]) + 0.5, 0.5 - min_row), 3.5 - min_row)
            hx, hy = self._edge_grip(hx, hy, size, min_col, max_col, min_row, max_row)
            return (int(round(gx + (min_col + hx) * gw / 6.0)), int(round(gy + (min_row + hy) * gh / 4.0)))

        # No bounds: derive the same point from the cell centers.
        min_idx = min_row * 6 + min_col
        max_idx = max_row * 6 + max_col
        if max_idx >= len(grid.cell_centers):
            return None
        min_center = grid.cell_centers[min_idx]
        max_center = grid.cell_centers[max_idx]
        return (
            int(round((min_center[0] + max_center[0]) / 2.0)),
            int(round((min_center[1] + max_center[1]) / 2.0)),
        )

    def _decision_completes_board(
        self,
        grid: JigsawGridResult,
        spec: PieceSpec,
        decision: JigsawActionResult,
        chosen_action: Optional[int] = None,
    ) -> bool:
        if decision.action != "place" or decision.target is None:
            return False
        action = chosen_action
        if action is None:
            try:
                idx = grid.cell_centers.index(decision.target)
            except ValueError:
                return False
            row, col = divmod(idx, 6)
            action = col * N + row
        return (grid.board_mask | (spec.mask >> action)) == FULL_BOARD_MASK

    def _handle_completed_board(self) -> bool:
        """Waits for the result dialog of a finished board and confirms it.
        True when it was seen and clicked."""
        return self._confirm_board_result()

    def _board_counts(self, result_seen: bool) -> bool:
        """Does the board just handled as finished count? When its result
        was confirmed, or the board reads full (no result dialog on this
        server) or already cleared. Chaos run 2026-12-05: cells wrongly taken
        for filled (a refusal under lag) made a piece look like the last one;
        no result came, the board read 3 cells short, and it was counted
        twice with the real finish."""
        if result_seen:
            return True
        if not self.running:
            return False
        grid = self._read_board()
        counts = grid.grid_found and grid.board_mask in (FULL_BOARD_MASK, 0)
        if not counts:
            diag.log("DECISION", f"no result dialog and the board reads "
                                 f"{'?' if not grid.grid_found else format(grid.board_mask, '024b')}: "
                                 f"not finished, not counted", tag=self.diag_tag)
        return counts

    def _confirm_board_result(self) -> bool:
        self._suspect_mask = self._suspect_board = 0   # the next board starts empty
        # After the last piece slots in, the game shows a 3 s "board complete" animation
        # before the result dialog appears. Wait it out before polling for the OK button.
        # The result ("Puzzle complete! You received: ...") came 1.2 s after
        # the last piece on a real client (diag 20261122_082918); a fixed
        # 3 s wait came on top of that. A short pause for the last piece to
        # be drawn, then the OK points are watched.
        post_complete_wait = float(self.config.get("jigsaw_post_complete_wait", 0.3))
        if post_complete_wait > 0:
            self._debug_update("board_complete_wait", f"waiting {post_complete_wait:.1f}s")
            wait_end = time.perf_counter() + post_complete_wait
            while self.running and time.perf_counter() < wait_end:
                time.sleep(0.05)  # stays responsive to Stop

        animation_budget = float(self.config.get("jigsaw_completion_animation_wait", 5.0))
        confirm_budget = float(self.config.get("jigsaw_result_confirm_timeout", 8.0))
        total_budget = max(0.0, animation_budget + confirm_budget)
        offset_x = int(self.config.get("jigsaw_result_confirm_x_offset", 15))
        poll_interval = float(self.config.get("jigsaw_completion_poll_interval", 0.10))

        self._status(T("Board complete; waiting for the result dialog"))
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _handle_completed_board: polling up to {total_budget}s")
        self._debug_update("board_complete", f"polling up to {total_budget:.1f}s for result")

        deadline = time.perf_counter() + total_budget
        frame = None
        configured = self._result_ok_point()
        search_after = time.perf_counter() + float(self.config.get("jigsaw_result_search_after", 2.5))
        baselines = {point: patch for point, patch in (self._result_baseline or {}).items() if patch is not None}
        before = self._result_before
        self._result_before = None
        if configured is not None and configured not in baselines and before is not None:
            # The OK point was saved during this round (another window found
            # it) after the crate: no picture of its place from before. The
            # window as it was right before the last placement gives one.
            # Without it the whole window was searched at once, and with
            # characters moving in the world (rig run 20261204_155744) a
            # spot beside the dialog was clicked, then saved for every window.
            patch = self._patch_of(before, configured)
            if patch is not None:
                baselines[configured] = patch
        steady = {point: 0 for point in baselines}
        prev_patch = {point: None for point in baselines}
        prev_gray = None
        last_pick = None
        missed = []         # found-on-screen points whose click left the result up
        # Without a shipped template there is no button to search the whole
        # window for, and with neither a set OK point nor a picture of the
        # window from before the board was finished there is nothing to see.
        use_template = self.detector.has_confirm_template()
        with diag.loop("poll result confirm", tag=self.diag_tag, budget=total_budget,
                       at=configured or "found on screen", template=use_template) as lp:
            while self.running and time.perf_counter() < deadline:
                lp.frame()
                target = None
                ok_pos = None
                if use_template:
                    frame = self.capture_full_window()
                    ok_pos = self.detector.detect_confirm_button(frame)
                if ok_pos is not None:
                    target = (ok_pos[0] + offset_x, ok_pos[1])
                    lp.set("result", f"OK template at {ok_pos}, click {target}")
                if target is None and configured is not None and baselines:
                    # The saved OK point (found on an earlier board, or set
                    # by the player): only that spot is watched. The dialog
                    # must be seen there, changed from before the crate and
                    # drawn still.
                    for point, baseline in baselines.items():
                        patch = dialog_watch.read_patch(self._dialog_grab, point,
                                                        (baseline.shape[1], baseline.shape[0]))
                        change = dialog_watch.difference(patch, baseline)
                        lp.score("change", change or 0.0)
                        still = dialog_watch.difference(patch, prev_patch[point])
                        prev_patch[point] = patch
                        # Dialog-sized only (real result dialogs: 37-43); the
                        # world behind the OK point moves it by up to ~15.
                        up = change is not None and change >= dialog_watch.DIALOG \
                            and still is not None and still < dialog_watch.STABLE * 2
                        steady[point] = steady[point] + 1 if up else 0
                        if steady[point] >= 2:
                            target = point
                            lp.set("result", f"dialog seen at {point} (change {change:.1f})")
                if target is None and ok_pos is None and before is not None and (
                        configured is None or not baselines or time.perf_counter() >= search_after):
                    # No saved OK point (or nothing came up there): found on
                    # screen, whatever dialog came up, wherever.
                    gray = self._gray_window()
                    pick = self._pick_result_button(before, gray, prev_gray, skip=missed)
                    prev_gray = gray
                    lp.set("seen", pick)
                    if pick is not None and last_pick is not None \
                            and abs(pick[0] - last_pick[0]) <= 4 and abs(pick[1] - last_pick[1]) <= 4:
                        target = pick       # the same button twice in a row: drawn, not a passing effect
                        lp.set("result", f"OK found at {pick}")
                    last_pick = pick
                if target is not None and self._on_foreign_yes(target):
                    # An invite came up where the jigsaw's Yes is, and the
                    # OK is under its Yes: not clicked while it is there
                    lp.count("foreign_dialog")
                    target = None
                if target is not None:
                    own = self._own_question_open()
                    if own is not None:
                        # One of the bot's own questions, not the result:
                        # a late "Place the piece here?" of the last piece
                        # is answered (the board finishes on its Yes).
                        lp.count(f"own_{own}_dialog")
                        target = None
                        steady = {point: 0 for point in steady}
                        last_pick = None
                        if own == "place" and self._asked[0] == "place":
                            self._confirm_late_place_in_result_wait()
                if target is not None and not self._result_button_at(target):
                    # Where the result's OK was before, something else is
                    # drawn (the gap between an invite's Yes and No)
                    lp.count("not_the_result_button")
                    target = None
                    steady = {point: 0 for point in steady}
                    last_pick = None
                if target is not None:
                    if DEBUG_PRINTS or diag.ENABLED:
                        self._dbg(f"[JigsawBot W{self.bot_id + 1}] clicking result confirm at {target}")
                    self._debug_update("result_confirm", f"click={target}", decision_target=target)
                    self._remember_result_look(target)
                    if not self._click_window_point(target, T("Confirm jigsaw result"), park_at=self._parked_point(),
                                                    guard=lambda: not self._on_foreign_yes(target)):
                        time.sleep(poll_interval)
                        continue
                    if target != configured and ok_pos is None and before is not None:
                        if not self._check_result_gone(before, target, skip=missed):
                            # The result is still up with its button elsewhere
                            # (the point found came up before the result did:
                            # release tests 2026-12-06, a click beside the
                            # dialog, the result left open and taken for an
                            # invite next round): looked for again, that point
                            # left out, with every check of this loop
                            missed.append(target)
                            last_pick = None
                            continue
                    elif target in baselines:
                        self._check_result_gone_at(target, baselines[target])
                    time.sleep(float(self.config.get("jigsaw_action_delay", 0.08)))
                    return True
                time.sleep(poll_interval)
            lp.set("result", "not found")
        if diag.ENABLED and self.running:
            diag.image("jigsaw_result_confirm_not_found", frame if frame is not None
                       else self.capture_full_window(), tag=self.diag_tag)

        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] result dialog not seen within {total_budget}s")
        self._status(T("Jigsaw result dialog not seen — nothing clicked"))
        return False

    # Positions and facts found on screen once and kept: they do not move
    # between rounds (the game draws its dialogs at the same place every
    # time), so they are not searched for again. Shared by the windows of a
    # run (they have the same size) and saved in the settings through
    # on_setting_learned for the next runs.
    _learned_settings: Dict[str, object] = {}
    _learned_lock = threading.Lock()

    def _setting(self, key: str):
        """A setting: what this run learned (newest), else the config."""
        with JigsawBot._learned_lock:
            if key in JigsawBot._learned_settings:
                return JigsawBot._learned_settings[key]
        return self.config.get(key)

    def _learn_setting(self, key: str, value) -> None:
        """Keeps a found position / fact for the rest of the run and has
        the GUI save it, so the next runs do not look for it again."""
        with JigsawBot._learned_lock:
            if JigsawBot._learned_settings.get(key, self.config.get(key)) == value:
                return
            JigsawBot._learned_settings[key] = value
        self.config[key] = value
        diag.log("DECISION", f"learned {key} = {value}: kept and saved", tag=self.diag_tag)
        if self.on_setting_learned is not None:
            try:
                self.on_setting_learned(key, value)
            except Exception:
                diag.exc("saving a learned setting", tag=self.diag_tag)

    # Aim correction per piece size, in cells (cols, rows): where this
    # server puts a piece compared to where it is aimed (_note_landing_shift,
    # _grip_retry). Saved as {"3x2": [1, 0]}: a player who moves to another
    # server keeps a correction that may be wrong there; the first placement
    # it spoils corrects it again (_grip_retry, _uncorrected_retry,
    # _note_landing_shift).
    _CORRECTION_KEY = "jigsaw_landing_correction"
    _correction_lock = threading.Lock()
    # Sizes whose aim (_grip_retry) a landing away from the edges proved in
    # this window, never saved (the next run may be on another server). Per
    # window, not shared like the corrections: windows on two servers that
    # grip differently each find their own grip (real-client rig 2026-12-07:
    # proven by a reference-grip window, a top-left-grip window no longer
    # tried the other grip and discarded its Z). It costs at most one extra
    # placement click per window and size on a single server.
    @property
    def _grip_proven(self) -> set:
        proven = self.__dict__.get("_grip_proven_own")
        if proven is None:
            proven = self.__dict__["_grip_proven_own"] = set()
        return proven

    @property
    def _landing_correction(self) -> Dict[Tuple[int, int], Tuple[int, int]]:
        """The aim corrections in force (a copy): learned this run by any
        window, else saved by an earlier run. Broken entries are left out."""
        raw = self._setting(self._CORRECTION_KEY)
        table: Dict[Tuple[int, int], Tuple[int, int]] = {}
        if not isinstance(raw, dict):
            return table
        for key, value in raw.items():
            try:
                w, h = (int(part) for part in str(key).split("x"))
                dc, dr = int(value[0]), int(value[1])
            except (TypeError, ValueError, IndexError):
                continue
            if 1 <= w <= 3 and 1 <= h <= 3 and (dc, dr) != (0, 0) \
                    and max(abs(dc), abs(dr)) <= self._SHIFT_MAX:
                table[(w, h)] = (dc, dr)
        return table

    def _set_landing_correction(self, size: Tuple[int, int], value: Optional[Tuple[int, int]]) -> None:
        """Sets (None or (0, 0): drops) the aim correction of a piece size
        for every window, and has the GUI save it."""
        with JigsawBot._correction_lock:
            table = self._landing_correction
            if value is None or tuple(value) == (0, 0):
                table.pop(size, None)
            else:
                table[size] = (int(value[0]), int(value[1]))
            self._grip_proven.discard(size)    # proven for the old aim, not this one
            self._learn_setting(self._CORRECTION_KEY,
                                {f"{w}x{h}": [dc, dr] for (w, h), (dc, dr) in sorted(table.items())})

    @classmethod
    def reset_learned_settings(cls) -> None:
        """A new run starts from the saved settings (the GUI passes them)."""
        with cls._learned_lock:
            cls._learned_settings.clear()
        with JigsawBot._pace_lock:
            JigsawBot._careful_left = 0    # each run starts with the quick clicks
            JigsawBot._quick_since_loss = None

    def _result_ok_point(self) -> Optional[Tuple[int, int]]:
        """The saved OK point of the result dialog, if it belongs to this
        window size (found or set on another size, it is looked for again)."""
        value = self._setting("jigsaw_result_button_pos")
        try:
            point = (int(value[0]), int(value[1])) if value and len(value) == 2 else None
        except (TypeError, ValueError):
            return None
        if point is None:
            return None
        size = (self._setting("position_window_sizes") or {}).get("jigsaw_result_button_pos")
        if size:
            try:
                _, _, w, h = self.window_manager.get_window_rect()
                if [int(w), int(h)] != [int(size[0]), int(size[1])]:
                    return None
            except Exception:
                diag.exc("result OK point: window size", tag=self.diag_tag)
        return point

    def _clear_result_baseline(self) -> Optional[Dict[Tuple[int, int], np.ndarray]]:
        """The OK points' look with no dialog up, taken before a crate. A
        result still drawn there (left open) keeps the picture from before:
        taken with the result up, the result would match it and never be
        seen as left open (release tests 2026-12-06: taken for an invite,
        a pause)."""
        old = self._result_baseline or {}
        fresh = {}
        for point in self._result_points():
            before = old.get(point)
            if before is not None and dialog_watch.still_up(self._dialog_grab, point, before) \
                    and self._looks_like_result(point):
                fresh[point] = before
            else:
                fresh[point] = dialog_watch.read_patch(self._dialog_grab, point)
        return fresh or None

    def _result_points(self) -> List[Tuple[int, int]]:
        """The player's OK point for the result dialog (jigsaw_result_button_pos),
        watched as a patch; empty when it is not set: the dialog is then
        found on screen (_pick_result_button)."""
        point = self._result_ok_point()
        return [point] if point is not None else []

    @staticmethod
    def _patch_of(gray: np.ndarray, point: Tuple[int, int]) -> Optional[np.ndarray]:
        """The dialog_watch patch around ``point``, cut from a gray window picture."""
        w, h = dialog_watch.PATCH
        x, y = int(point[0]) - w // 2, int(point[1]) - h // 2
        if gray is None or x < 0 or y < 0 or y + h > gray.shape[0] or x + w > gray.shape[1]:
            return None
        return gray[y:y + h, x:x + w].copy()

    def _gray_window(self) -> Optional[np.ndarray]:
        self.capture.invalidate()
        frame = self.capture_full_window()
        if frame is None or frame.ndim != 3:
            self._last_window_bgr = None
            return None
        self._last_window_bgr = frame
        return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    def _pick_result_button(self, before: np.ndarray, gray: Optional[np.ndarray],
                            prev: Optional[np.ndarray], skip=()) -> Optional[Tuple[int, int]]:
        """The result dialog's OK, found as a dialog that came up anywhere in
        the window since ``before`` (dialog_watch.find_dialogs). Nothing about
        its place is assumed (diag 20261122_082918: the OK was 80 px from
        where a fixed point had it). Panels mostly on the board are the
        board's own "complete" effect. With several buttons the one where
        the OK was found last wins, then the one nearest the Confirm button
        (same height first): game dialogs put their buttons on one line."""
        if gray is None:
            return None
        puzzle = None
        bounds = self.detector.current_grid_bounds()
        if bounds and len(bounds) == 4:
            gx, gy, gw, gh = (int(v) for v in bounds)
            puzzle = (gx - 8, gy - 8, gw + 16, gh + 16)   # the board, where its "complete" effect plays
        buttons = []
        board = None
        bgr = self._last_window_bgr
        if self._board_look is not None and bgr is not None and bgr.shape[:2] == gray.shape[:2]:
            board = dialog_watch.board_blocks(bgr, self._board_look)
        for (x, y, w, h), found in dialog_watch.find_dialogs(before, gray, prev, board=board):
            if puzzle is not None:
                px, py, pw, ph = puzzle
                ix = max(0, min(x + w, px + pw) - max(x, px))
                iy = max(0, min(y + h, py + ph) - max(y, py))
                if ix * iy > 0.5 * w * h:
                    continue
            buttons.extend(found)
        # points clicked already without closing the result
        buttons = [b for b in buttons if not any(abs(b[0] - m[0]) <= 8 and abs(b[1] - m[1]) <= 8 for m in skip)]
        if not buttons:
            return None
        learned = self._learned_result_point
        confirm = self.confirm_button_pos

        def rank(point):
            near_learned = 0 if learned and abs(point[0] - learned[0]) <= 8 and abs(point[1] - learned[1]) <= 8 else 1
            if confirm is None:
                return (near_learned, 0, 0)
            return (near_learned, abs(point[1] - confirm[1]), abs(point[0] - confirm[0]))

        best = min(buttons, key=rank)
        return (int(best[0]), int(best[1]))

    def _remember_result_size(self) -> None:
        """The window size the OK point belongs to (a resized window makes it stale)."""
        try:
            _, _, w, h = self.window_manager.get_window_rect()
        except Exception:
            return
        sizes = dict(self._setting("position_window_sizes") or {})
        if sizes.get("jigsaw_result_button_pos") != [int(w), int(h)]:
            sizes["jigsaw_result_button_pos"] = [int(w), int(h)]
            self._learn_setting("position_window_sizes", sizes)

    def _check_result_gone(self, before: np.ndarray, point: Tuple[int, int], skip=()) -> bool:
        """After the OK click: the dialog gone means the button was the OK
        (remembered for the next board); still there, it is clicked once more.
        False: the result is still up with a button somewhere else (the
        caller looks for it again).
        Gone means no dialog anywhere for jigsaw_result_gone_hold seconds,
        not just two looks: release tests 2026-12-06, a panel that was not
        the result got the click and went away by itself, the result came
        0.2 s later, and the panel's place was taken for the OK."""
        timeout = float(self.config.get("jigsaw_result_gone_timeout", 1.2))
        hold = float(self.config.get("jigsaw_result_gone_hold", 0.8))
        deadline = time.perf_counter() + timeout
        clear_since = None
        while self.running:
            now = time.perf_counter()
            if now >= deadline and (clear_since is None or now - clear_since >= hold):
                break
            time.sleep(0.1)
            pick = self._pick_result_button(before, self._gray_window(), None, skip=skip)
            # Another button still seen is the dialog still up (real run
            # 2026-11-26: the click missed the OK, the finder then saw the
            # real OK, and the missed point was saved as the OK for every
            # later board and run).
            if pick is None:
                if clear_since is None:
                    clear_since = time.perf_counter()
                if time.perf_counter() - clear_since >= hold:
                    # It was the OK: kept, and only that spot is watched from now on
                    self._learned_result_point = point
                    self._learn_setting("jigsaw_result_button_pos", [int(point[0]), int(point[1])])
                    self._remember_result_size()
                    return True
                continue
            clear_since = None
            if pick != point:
                diag.log("DECISION", f"result dialog still up after the click at {point} (a button at {pick}): "
                                     "not learned, looked for again", tag=self.diag_tag)
                return False
        if self.running:
            diag.log("DECISION", f"result dialog still up after the OK click at {point}: clicking again",
                     tag=self.diag_tag)
            self._click_window_point(point, T("Confirm jigsaw result (again)"), park_at=self._parked_point(),
                                     guard=lambda: not self._on_foreign_yes(point) and self._looks_like_result(point))
        return True

    def _check_result_gone_at(self, point: Tuple[int, int], baseline: np.ndarray) -> None:
        """After the OK click at the saved OK point: still dialog-sized there
        (every read) a moment later means the click was lost; it is clicked
        once more. Rig run 20261201_122507: the OK click was not taken, the
        result dialog stayed, the next round clicked the crate dialog's
        Confirm point on its body twice and paused."""
        deadline = time.perf_counter() + float(self.config.get("jigsaw_result_gone_timeout", 1.2))
        while self.running and time.perf_counter() < deadline:
            time.sleep(0.15)
            if not dialog_watch.still_up(self._dialog_grab, point, baseline, reads=2):
                return
        if self.running:
            diag.log("DECISION", f"result dialog still up after the OK click at {point}: clicking again",
                     tag=self.diag_tag)
            self._click_window_point(point, T("Confirm jigsaw result (again)"), park_at=self._parked_point(),
                                     guard=lambda: not self._on_foreign_yes(point) and self._looks_like_result(point))

    def _result_dialog_left_open(self) -> Optional[Tuple[int, int]]:
        """The saved OK point when the result dialog still shows there (a lost
        OK click), else None. Its baseline is from the last round's start."""
        points = self._result_points()
        for point, baseline in (self._result_baseline or {}).items():
            if baseline is not None and point in points \
                    and dialog_watch.still_up(self._dialog_grab, point, baseline):
                if self._looks_like_result(point):
                    return point
                diag.log("DECISION", f"something is open at the result OK {point}, but it does not look like "
                                     "the result dialog the bot confirmed: not clicked there", tag=self.diag_tag)
        # Where the bot last clicked a result, its point not saved yet (it is
        # saved once the result is seen gone): recognized by its look alone.
        # Release tests 2026-12-06: both OK clicks of a result found on
        # screen were lost; with no saved point it was taken for an invite.
        look = self._result_look
        if look is not None and look[0] not in points \
                and time.perf_counter() - self._result_look_at < self._RESULT_LOOK_FRESH \
                and self._looks_like_result(look[0]):
            return look[0]
        return None

    _RESULT_LOOK_FRESH = 60.0   # s after its click a result's look is looked for where it was clicked

    def _own_question_open(self) -> Optional[str]:
        """The kind ("crate", "discard", "place") of the bot's own question
        dialog open over the Confirm button, read by its message line
        against the proven texts; None when none of them is."""
        if self.dry_run or self.confirm_button_pos is None or not self._own_texts:
            return None
        mask = self._text_mask()
        if mask is None or np.count_nonzero(mask) < self._TEXT_MIN_PIXELS:
            return None
        best = None
        for kind, looks in self._own_texts.items():
            if looks:
                dist = min(self._text_distance(mask, m) for m in looks)
                if dist < self._SAME_TEXT and (best is None or dist < best[1]):
                    best = (kind, dist)
        return best[0] if best else None

    def _confirm_late_place_in_result_wait(self) -> None:
        """The last piece's "Place the piece here?" came up while the bot
        already waited for the result (a stuttering client): its Yes places
        the piece, and the result follows."""
        diag.log("DECISION", "the last piece's place dialog is open during the result wait: confirming it",
                 tag=self.diag_tag)
        self._status(T("The placement dialog is still open; confirming it"))
        if self._click_window_point(self.confirm_button_pos, T("Confirm placement (late dialog)"),
                                    park_at=self._parked_point(), guard=lambda: self._own_dialog("place")):
            if self._place_dialog is not True:
                self._place_dialog = True
                self._learn_setting("jigsaw_place_dialog", True)

    def _remember_result_look(self, point: Tuple[int, int]) -> None:
        """The result dialog is up with its OK at ``point``: its look there
        (the button patch and the message line above it) is what a result
        dialog left open must look like later."""
        if self.dry_run:
            return
        patch = dialog_watch.read_patch(self._dialog_grab, point)
        if patch is not None:
            self._result_look = (tuple(point), patch, self._text_mask(point))
            self._result_look_at = time.perf_counter()

    # The windows of a run share the learned OK point, but each finds its
    # own result button a pixel or two apart: a look saved this close to a
    # point is that point's look (release tests 2026-12-06: look saved at
    # (399, 321), the shared point (399, 319), the open result refused).
    _RESULT_LOOK_NEAR = 6

    def _result_look_near(self, point: Tuple[int, int]):
        """The saved result look when it was taken at or near ``point``
        (compared at the look's own point), else None."""
        look = self._result_look
        if look is None or abs(look[0][0] - int(point[0])) > self._RESULT_LOOK_NEAR \
                or abs(look[0][1] - int(point[1])) > self._RESULT_LOOK_NEAR:
            return None
        return look

    def _result_button_at(self, point: Tuple[int, int]) -> bool:
        """In the result wait: is the result's OK button drawn at ``point``,
        as when the bot clicked it there before? Only the button is compared
        (the message line names the reward, different from board to board).
        Not known yet for this point: True. Chaos round 8 replay: a board
        taken as finished (a suspect cell counted as filled) was not; 13 s
        into its result wait a guild invite came, the saved OK point lay
        between its Yes and No, and that click counted a board with no
        reward."""
        look = self._result_look_near(point)
        if self.dry_run or look is None:
            return True
        patch = dialog_watch.read_patch(self._dialog_grab, look[0])
        diff = dialog_watch.difference(patch, look[1])
        if diff is not None and diff < dialog_watch.SAME_DIALOG:
            return True
        diag.log("DECISION", f"something is open at the result OK {point}, but its button does not look like "
                             f"the result's (difference {diff}): not clicked", tag=self.diag_tag)
        return False

    def _looks_like_result(self, point: Tuple[int, int]) -> bool:
        """Does what is open at ``point`` look like the result dialog the bot
        clicked there before? Chaos run 2026-12-05: a party invite was open,
        the result OK point (399, 319) fell between its Yes and No, the
        "result left open" path clicked there twice. Any dialog-sized change
        there passed; the foreign-dialog guard only covers the Confirm
        point. Unknown look: no (it is waited out like any other dialog)."""
        if self.dry_run:
            return True
        if self._own_question_open() is not None:
            return False   # one of the bot's own questions is open there
        look = self._result_look_near(point)
        if look is None:
            return False
        point = look[0]
        patch = dialog_watch.read_patch(self._dialog_grab, point)
        diff = dialog_watch.difference(patch, look[1])
        if diff is None:
            return False
        then, now = look[2], self._text_mask(point)
        if then is None or now is None:
            text_same, text_read = then is None and now is None, False
        else:
            few_then = np.count_nonzero(then) < self._TEXT_MIN_PIXELS
            few_now = np.count_nonzero(now) < self._TEXT_MIN_PIXELS
            if few_then or few_now:
                text_same, text_read = few_then and few_now, False
            else:
                text_same, text_read = self._text_distance(now, then) < self._SAME_TEXT, True
        if diff < dialog_watch.SAME_DIALOG:
            same = text_same
        else:
            # The button drawn otherwise than before the click (pressed or
            # lit after a click the game lost: real-client release tests
            # 2026-12-06, the second OK click was refused here and the open
            # result led to a pause): still the result when its message
            # line reads the same. The button may be lit as well, by how much
            # depends on the client: the cursor stands on it for the re-click
            # (release tests 2026-12-06: 43 from its look, the second click
            # refused, a pause). An invite there has its own message line
            # (text distance 0.9 and more).
            same = text_read and text_same
        if not same:
            diag.log("DECISION", f"not the result dialog at {point}: button {diff:.1f} from its look, "
                                 f"message {'the same' if text_same else 'different'}", tag=self.diag_tag)
        return same

    def _open_crate_and_confirm(self, crate_point: Tuple[int, int], section: str) -> Optional[Tuple[int, int]]:
        """Open a crate, confirm it, and park the cursor with one foreground lock hold."""
        self._asked = ("crate", time.perf_counter())
        self._left_open_place = None
        self._status(T("Open {section} jigsaw crate at ({crate_point}, {crate_point2})",
                       section=section, crate_point=crate_point[0], crate_point2=crate_point[1]))
        if self.confirm_button_pos is None:
            return self._current_cursor_relative()

        confirm_point = self.confirm_button_pos
        parked = self._parked_point()
        self._crate_dialog_seen = True     # unknown in a dry run / on an early return: as before
        if self.dry_run:
            return parked

        cursor_settle = float(self.config.get("timing_cursor_settle", 0.008))
        # No fixed wait before the Yes: it goes out once the dialog is seen
        # (dialog-sized change, drawn still for 3 reads).
        between_click_delay = float(self.config.get("jigsaw_crate_confirm_delay", 0.0))

        with self._hold():
            if not self._focus():
                self._crate_dialog_seen = None    # nothing was clicked
                return parked
            # Read after the focus: a minimized window was just restored and
            # has its real place only now.
            left, top, _, _ = self.window_manager.get_window_rect()
            crate_x, crate_y = left + crate_point[0], top + crate_point[1]
            confirm_x, confirm_y = left + confirm_point[0], top + confirm_point[1]
            parked_x, parked_y = left + parked[0], top + parked[1]
            switched = self._switched
            self._verify_capture()
            self._glide_to(crate_x, crate_y)
            self._hover(switched)
            baseline = self._clean_baseline()
            self._crate_confirm_baseline = baseline
            self._press(hovered=True)

            def click_crate_again():
                self._status(T("The crate did not open; clicking it again"))
                if self._focus():
                    self._glide_to(crate_x, crate_y)
                    self._press(switched=self._switched)

            # Click "confirm" when the dialog is there, not a fixed time later.
            dialog_up = self._wait_for_dialog(baseline, between_click_delay, click_again=click_crate_again)
            if not self.running:
                return parked   # stopped while waiting: leave the dialog alone
            self._crate_dialog_seen = dialog_up
            self._crate_dialog_as = self._dialog_seen_as if dialog_up else None
            self._board_candidate = self._read_board_look() if dialog_up else None
            if not dialog_up:
                # No dialog came — or the confirm area could not be read
                # (no baseline), so there is no telling: a confirm click
                # would land in the game world. The round finds no new
                # piece and tries again (and pauses after a few in a row).
                if baseline is None:
                    diag.log("DECISION", "open crate: confirm area unreadable -> confirm not clicked",
                             tag=self.diag_tag)
                    self._status(T("Could not read the Confirm area after clicking the crate; not clicking Confirm"))
                else:
                    diag.log("DECISION", "open crate: no dialog seen -> confirm not clicked", tag=self.diag_tag)
                    self._status(T("No dialog appeared after clicking the crate; not clicking Confirm"))
                self.human.move_to(parked_x, parked_y)
                return parked
            self._glide_to(confirm_x, confirm_y)
            # The rest on Yes first, then the check, then the press: checked
            # before the rest, an invite that came up during it got the Yes
            # (chaos round 8 replay: up 6 ms after the check, accepted).
            # (the crate's tooltip goes with the cursor: the line it may
            # have covered is read again before the rest, so an invite
            # that comes up during the rest still changes it)
            self._retake_open_text("crate")
            self._hover()
            if not self._own_dialog("crate"):
                # Someone else's dialog came up over the crate's (checked
                # with the cursor on Yes, right before the press): no Yes on it
                self._crate_dialog_seen = False
                self._crate_dialog_as = None
                self.human.move_to(parked_x, parked_y)
                return parked
            self._press(hovered=True)
            self._crate_yes_at = time.perf_counter()
            self.human.move_to(parked_x, parked_y)
            if cursor_settle > 0:
                self.human.sleep(cursor_settle)
        piece_wait = float(self.config.get("jigsaw_post_crate_piece_wait", 0.03))
        if piece_wait > 0:
            time.sleep(piece_wait)
        return parked

    def _parked_point(self) -> Optional[Tuple[int, int]]:
        """Where the cursor rests between actions (rest_point): beside the
        confirm button, where a held piece leaves the watched Confirm area
        clear, and clear of the grid, the crate slots and the inventory
        (checked by layout_problem)."""
        if self.confirm_button_pos is None:
            return None
        return rest_point(self.config, self._grid_width(), self._window_width())

    def _grid_width(self) -> Optional[float]:
        bounds = self.detector.current_grid_bounds()
        try:
            return float(bounds[2])
        except (TypeError, ValueError, IndexError):
            return None

    def _window_width(self) -> Optional[int]:
        try:
            return int(self.window_manager.get_window_rect()[2])
        except Exception:
            diag.exc("window width", tag=self.diag_tag)
            return None

    _PARK_SETTLE = 0.03     # seconds the game gets to redraw a held piece at the parked cursor
    _PIECE_POLL = 0.03      # seconds between looks for the piece after a crate
    _SWITCH_SETTLE = 0.04   # seconds the game gets to track the cursor after a focus switch

    def _glide_to(self, x: int, y: int) -> None:
        """Screen point; input_lock held, window in front."""
        self.human.glide_to(x, y, self._glide)

    def _hover(self, switched: bool = False) -> None:
        """The rest on the target before a press (see _press): short in the
        window that had the focus already, longer right after a focus switch
        or while the careful timing is on (_click_lost)."""
        cursor_settle = float(self.config.get("timing_cursor_settle", 0.008))
        careful = switched or self._careful_now()
        base = self._careful_hover if careful else self._hover_settle
        self._last_click_quick = not careful and base < self._careful_hover
        hover = max(cursor_settle, base, self._SWITCH_SETTLE if switched else 0.0)
        if hover > 0:
            self.human.sleep(hover)

    # Clicks sent with the careful timing after quick ones were lost; shared
    # by the windows of a run (same game, same machine), reset per run. One
    # lost click alone proves nothing (crate clicks were lost now and then
    # with the careful timing too); a second one within LOSS_WINDOW quick
    # clicks does.
    CAREFUL_CLICKS = 200
    LOSS_WINDOW = 50
    _careful_left = 0
    _quick_since_loss: Optional[int] = None   # quick clicks since the last lost one (None: none lost)
    _pace_lock = threading.Lock()

    @staticmethod
    def _careful_now() -> bool:
        return JigsawBot._careful_left > 0

    def _count_click(self) -> None:
        back = False
        with JigsawBot._pace_lock:
            if self._last_click_quick and JigsawBot._quick_since_loss is not None:
                JigsawBot._quick_since_loss += 1
            if JigsawBot._careful_left > 0:
                JigsawBot._careful_left -= 1
                back = JigsawBot._careful_left == 0
        if back:
            diag.log("DECISION", "careful click timing done: quick clicks again", tag=self.diag_tag)

    def _click_lost(self, what: str) -> None:
        """A click the game did not take (no dialog came, a dialog stayed
        open). When it went out with the quick timing and another quick one
        was lost shortly before, the next CAREFUL_CLICKS clicks of every
        window use the careful timing."""
        if not self._last_click_quick:
            return
        with JigsawBot._pace_lock:
            recent = JigsawBot._quick_since_loss
            JigsawBot._quick_since_loss = 0
            careful = recent is not None and recent <= self.LOSS_WINDOW
            if careful:
                first = JigsawBot._careful_left <= 0
                JigsawBot._careful_left = self.CAREFUL_CLICKS
        if not careful:
            diag.log("DECISION", f"{what}: a quick click was not taken (first one lately: timing kept)",
                     tag=self.diag_tag)
            return
        diag.log("DECISION", f"{what}: another quick click was not taken ({recent} quick clicks after the "
                             f"last) -> careful click timing for the next {self.CAREFUL_CLICKS} clicks",
                 tag=self.diag_tag)
        if first:
            self._status(T("Quick clicks were not taken; clicking more slowly for a while"))

    def _press(self, button: str = "left", switched: bool = False, hovered: bool = False) -> None:
        """Clicks where the cursor was just taken (input_lock held, window in
        front), the way the game sees a click: the cursor rests on the target
        for a few frames first (the button under it is "hovered" only after
        the game read it there; after a focus switch the game first has to
        notice the cursor at all), the button stays down for a few frames, and
        the cursor stays on the target a moment after the release (a cursor
        that leaves right away is read off the button when the release is
        handled). ``hovered``: the caller already rested there (_hover)."""
        if not hovered:
            self._hover(switched)
        hold = self._click_hold if self._last_click_quick else max(self._click_hold, self._careful_hold)
        self._stale_settled_at = -1e9   # whatever is over Confirm after this click is a new sighting
        self.human.click(button=button, hold=hold)
        self._count_click()
        if self._release_settle > 0:
            self.human.sleep(self._release_settle)

    def _focus(self) -> bool:
        """Brings this window to the front. input_lock must be held.

        False means the OS did not put the window in front (or the bot was
        stopped): a click sent now would land in whatever is in front — with
        several clients, in another client's puzzle — so the caller must send
        nothing. ``self._switched`` tells whether it was a real switch
        (another window had the focus)."""
        self._switched = False
        if not self.running:
            return False
        before = getattr(self.window_manager, "last_switch_time", 0.0)
        ok = self.window_manager.activate_window()
        if ok is False:
            ok = self.window_manager.activate_window(force_activate=True)
        self._switched = getattr(self.window_manager, "last_switch_time", 0.0) != before
        if ok is False:
            now = time.perf_counter()
            if now - self._last_focus_log >= 5.0:
                self._last_focus_log = now
                self._status(T("Could not bring the game window to the front — input skipped"))
            return False
        return True

    def _park_cursor(self, cursor_rel: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
        """Moves the cursor back to where the piece is held (after a click
        elsewhere in the window)."""
        if cursor_rel is None or self.dry_run:
            return cursor_rel
        with self._hold():
            self._restore_cursor(cursor_rel)
        return cursor_rel

    def _click_window_point(self, point: Tuple[int, int], description: str,
                            park_at: Optional[Tuple[int, int]] = None,
                            on_target: Optional[Callable[[], None]] = None,
                            guard: Optional[Callable[[], bool]] = None) -> bool:
        """Clicks a window-relative point. With ``park_at`` the cursor is taken
        there right after the click, in the same lock hold: a piece that is
        still on the cursor (the click was not accepted) must not stay over
        the grid, where it looks exactly like placed cells. ``on_target`` is
        called with the cursor resting on the point, right before the press."""
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _click_window_point: {description} rel={point} dry_run={self.dry_run}")
        self._status(T("{description} at ({point}, {point2})",
                       description=description, point=point[0], point2=point[1]))
        self._last_click_sent = False
        if self.dry_run:
            return False
        cursor_settle = float(self.config.get("timing_cursor_settle", 0.008))
        with self._hold():
            # Fast path inside activate_window early-returns when our HWND is already foreground.
            if not self._focus():
                diag.log("DECISION", f"{description}: window not in front, click NOT sent", tag=self.diag_tag)
                return False
            # Read after the focus: a restored window has its real place only now.
            left, top, _, _ = self.window_manager.get_window_rect()
            screen_x, screen_y = left + point[0], top + point[1]
            switched = self._switched
            self._glide_to(screen_x, screen_y)
            # After a focus switch the game first has to notice the cursor (and
            # move the held piece to it); a click sent sooner lands where the
            # cursor was the last time this window had it.
            self._hover(switched)
            if on_target is not None:
                on_target()
            if guard is not None and not guard():
                # Checked with the cursor on the point, right before the
                # press: a dialog that came up in the meantime is seen too
                if park_at is not None:
                    self.human.move_to(left + park_at[0], top + park_at[1])
                self.capture.invalidate()
                return False
            self._press(hovered=True)
            if park_at is not None:
                self.human.move_to(left + park_at[0], top + park_at[1])
                self.human.sleep(max(cursor_settle, self._PARK_SETTLE))
            self.capture.invalidate()
        self._last_click_sent = True
        return True

    def _right_click_current_position(self, description: str,
                                      cursor_rel: Optional[Tuple[int, int]] = None,
                                      then_move_to: Optional[Tuple[int, int]] = None) -> None:
        """Right-clicks where this window's piece is held (``cursor_rel``), or at
        the current cursor position when that is unknown. With ``then_move_to``
        the cursor (and the piece with it) goes there right after, in the
        same lock hold."""
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _right_click_current_position: {description} dry_run={self.dry_run}")
        self._status(description)
        if self.dry_run:
            return
        with self._hold():
            if not self._focus():
                return
            if cursor_rel is not None:
                self._restore_cursor(cursor_rel)
            self._press(button="right", switched=self._switched)
            if then_move_to is not None:
                self._settle_held_piece_at(then_move_to)

    def _discard_watch_point(self) -> Optional[Tuple[int, int]]:
        """Where the cursor rests while the discard dialog is awaited: far
        enough beside Confirm that a held piece (up to 3 cells wide) leaves
        the watched Confirm area uncovered (piece_watch_point). The cursor
        normally rests there anyway (rest_point). None when neither side fits
        in the window (the piece then stays where it is held)."""
        if self.dry_run or self.confirm_button_pos is None:
            return None
        win_w = self._window_width()
        if win_w is None:
            return None
        return piece_watch_point(self.confirm_button_pos, self._grid_width(), win_w)

    def _settle_held_piece_at(self, point: Tuple[int, int]) -> None:
        """Moves the cursor (input_lock held, window in front) and gives the
        game a moment to redraw the held piece there."""
        left, top, _, _ = self.window_manager.get_window_rect()
        self.human.move_to(left + point[0], top + point[1])
        self.human.sleep(max(float(self.config.get("timing_cursor_settle", 0.008)), self._PARK_SETTLE))
        self.capture.invalidate()

    def _move_held_piece(self, point: Tuple[int, int]) -> None:
        """Takes the cursor (and a held piece) to a window point. Nothing is
        clicked, and nothing moves when the cursor is there already."""
        if self.dry_run:
            return
        with self._hold():
            if self._cursor_at(point):
                return
            if self._focus():
                self._settle_held_piece_at(point)

    def _verify_capture(self) -> None:
        """While per-window capture is unproven, check it now (input_lock held,
        window just activated)."""
        if self.capture.needs_verification:
            settle = 0.1 - (time.perf_counter() - getattr(self.window_manager, "last_switch_time", 0.0))
            if settle > 0:
                time.sleep(settle)
            self.capture.verify()

    def _activate_window_for_jigsaw(self, description: str) -> None:
        if self.dry_run or self.window_manager is None:
            return
        try:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] _activate_window_for_jigsaw: {description}")
            self._status(description)
            with self._hold():
                self.window_manager.activate_window()
                self._verify_capture()
        except Exception as e:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] _activate_window_for_jigsaw ERROR: {e}")
            self._status(T("Could not activate jigsaw window: {e}", e=e))

    def _current_cursor_relative(self) -> Optional[Tuple[int, int]]:
        pos = self._cursor_position()
        if pos is None:
            return None
        left, top, _, _ = self.window_manager.get_window_rect()
        return (pos[0] - left, pos[1] - top)

    def _park_cursor_for_capture(self, grid: JigsawGridResult) -> Optional[Tuple[int, int]]:
        """Return the current cursor position without moving it.

        The piece sprite follows the cursor, so any movement before capture would
        drag the piece into the detection area. We capture wherever the cursor
        currently is and let the detector handle the cursor overlay.
        """
        return self._current_cursor_relative()

    def _configured_point(self, key: str) -> Optional[Tuple[int, int]]:
        value = self.config.get(key)
        if not value or len(value) != 2:
            return None
        try:
            return (int(value[0]), int(value[1]))
        except (TypeError, ValueError):
            return None

    def _resolve_piece(self, piece_id: str, figure_index: Optional[int], section: str) -> Optional[PieceSpec]:
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _resolve_piece: piece_id={piece_id} figure_index={figure_index} section={section}")
        if figure_index is not None:
            key = f"figure_{figure_index}"
            spec = self.pieces.get(key)
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] resolved by figure_index -> key={key} found={spec is not None}")
            return spec
        if piece_id in self.pieces:
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] resolved by piece_id={piece_id}")
            return self.pieces[piece_id]
        if section == "special":
            spec = self.pieces.get("jigsaw_piece_deluxe") or self.pieces.get("special_3x2")
            if DEBUG_PRINTS or diag.ENABLED:
                self._dbg(f"[JigsawBot W{self.bot_id + 1}] special fallback resolved: {spec.piece_id if spec else None}")
            return spec
        if DEBUG_PRINTS or diag.ENABLED:
            self._dbg(f"[JigsawBot W{self.bot_id + 1}] _resolve_piece: no match found for piece_id={piece_id}")
        return None

    def _build_piece_registry(self) -> Dict[str, PieceSpec]:
        pieces: Dict[str, PieceSpec] = {}
        for idx, figure in enumerate(FIGURES):
            pieces[f"figure_{idx}"] = PieceSpec(
                f"figure_{idx}",
                int(figure.value),
                idx,
                figure.max_offset,
            )

        # Default fixed top-section piece: a filled 3x2 rectangle anchored at
        # the top-left of the abstract board. More special masks can be added
        # by config as {"id": [[x,y], ...]} under jigsaw_special_piece_masks.
        pieces["special_3x2"] = PieceSpec(
            "special_3x2",
            _mask_from_offsets((x, y) for x in range(3) for y in range(2)),
            None,
            (3, 2),
        )

        for piece_id, offsets in self.config.get("jigsaw_special_piece_masks", {}).items():
            try:
                norm = [(int(x), int(y)) for x, y in offsets]
                max_x = max(x for x, _ in norm)
                max_y = max(y for _, y in norm)
                pieces[piece_id] = PieceSpec(
                    piece_id,
                    _mask_from_offsets(norm),
                    None,
                    (5 - max_x, 3 - max_y),
                )
            except Exception as e:
                if DEBUG_PRINTS or diag.ENABLED:
                    self._dbg(f"Invalid jigsaw special mask {piece_id}: {e}")
        return pieces

    def _report_problem(self, text: str) -> None:
        if self.on_problem is not None:
            try:
                self.on_problem(text)
            except Exception:
                diag.exc(tag=self.diag_tag)

    def _pause(self, reason: str) -> None:
        self._status(T("Jigsaw paused: {reason} (F5 or Resume to continue)", reason=reason))
        self._debug_update("paused", reason)
        self.paused = True
        self._report_problem(T("Jigsaw paused: {reason}", reason=reason))
        if self.on_pause_change is not None:
            try:
                self.on_pause_change(self.bot_id, True)
            except Exception:
                diag.exc(tag=self.diag_tag)
                pass

    def _debug_update(self, event: str, detail: str = "", **snapshot) -> None:
        if diag.ENABLED:
            extra = {k: v for k, v in snapshot.items() if k != "frame"}
            diag.log("STATE", f"{event}: {detail} {diag.summarize(extra, 80) if extra else ''}".rstrip(),
                     tag=self.diag_tag, depth=1)
        # Skip when no debug UI is attached: avoids per-event lock contention and
        # multi-MB frame.copy() that otherwise runs ~10x per loop iteration.
        if not self._debug_consumer:
            return
        with self._debug_lock:
            if "frame" in snapshot and isinstance(snapshot["frame"], np.ndarray):
                snapshot["frame"] = snapshot["frame"].copy()
            self._debug_snapshot.update(snapshot)
            self._debug_snapshot["status"] = detail or event
            self._debug_snapshot["last_event"] = event
            self._debug_events.append({"time": time.time(), "event": event, "detail": detail})
            if len(self._debug_events) > 300:
                del self._debug_events[:len(self._debug_events) - 300]

    def debug_snapshot(self) -> dict:
        # Polling for snapshots implies a consumer; enable recording from now on.
        self._debug_consumer = True
        with self._debug_lock:
            return dict(self._debug_snapshot)

    def debug_events(self) -> List[dict]:
        self._debug_consumer = True
        with self._debug_lock:
            return list(self._debug_events)

    def _save_debug(self, frame: np.ndarray, label: str) -> None:
        if not self.config.get("jigsaw_debug_screenshots", False):
            return
        try:
            os.makedirs(self.debug_dir, exist_ok=True)
            path = os.path.join(self.debug_dir, f"{int(time.time() * 1000)}_{label}.png")
            cv2.imwrite(path, frame)
        except Exception:
            diag.exc("jigsaw debug screenshot", tag=self.diag_tag)

    def _status(self, message: str) -> None:
        if diag.ENABLED:
            diag.log("STAT", message, tag=self.diag_tag, depth=1)
        if self.on_status_update:
            self.on_status_update(prefixed(f"[W{self.bot_id + 1}] ", message))

    def _dbg(self, message: str) -> None:
        """A decision trace line: diagnostic log (release builds too) and
        console when DEBUG_PRINTS is on."""
        if diag.ENABLED:
            text = message.split("] ", 1)[1] if message.startswith("[JigsawBot") and "] " in message else message
            diag.log("DECISION", text, tag=self.diag_tag, depth=1)
        if DEBUG_PRINTS:
            print(message)

    def _diag_header(self) -> None:
        try:
            keys = sorted(k for k in self.config if k.startswith("jigsaw_"))
            effective = {k: self.config.get(k) for k in keys}
            effective.update({
                "window_rect": self.window_manager.get_window_rect(),
                "confirm_button_pos": self.confirm_button_pos,
                "discard_action_pos": self.discard_action_pos,
                "inventory_pages": self._configured_inventory_pages(),
                "inventory_strip": {"rect": self._inventory_rect(),
                                    "fixed_fallback": {"width_from_right": self._inventory_width,
                                                       "y_offset": self._inventory_y_offset}},
                "mouse_backend_used": getattr(self.mouse_backend, "name", type(self.mouse_backend).__name__),
                "capture_mode": getattr(self.capture, "requested", None),
                "dry_run": self.dry_run,
                "human_like_clicking": self.human.enabled,
                "timing_cursor_settle": self.config.get("timing_cursor_settle"),
            })
            diag.set_effective(f"{self.diag_tag}_jigsaw", effective)
            diag.block("SESSION", f"jigsaw bot {self.diag_tag} starts with:",
                       [f"{k} = {v}" for k, v in effective.items()], tag=self.diag_tag)
        except Exception:
            diag.exc("jigsaw header", tag=self.diag_tag)


# Diagnostic log: entry/exit of every worker method (no-op while off).
diag.trace_class(JigsawBot, exclude=(
    "_status", "_dbg", "_debug_update", "debug_snapshot", "debug_events", "set_debug_consumer",
    "_diag_header", "_cursor_position", "_configured_point",
))
