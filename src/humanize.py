"""
Humanized input wrappers for mouse and keyboard.

When the bot's "Human-like behavior" setting is OFF, every wrapper forwards
directly to the underlying pyautogui / pynput call — behavior is byte-for-byte
identical to direct calls.

When the setting is ON, only click delays between fish clicks are maintained.
Mouse movement is direct (not curved). The humanize class provides unified
input handling with optional delays.

Use Humanizer instances per bot — they cache the enabled flag so hot loops
don't re-read the config on every input.
"""

from __future__ import annotations

import random
import threading
import time
from typing import Callable, Optional

import diag
import platforms
from input_backend import PyAutoGuiMouseBackend
from utils import note_click_event, note_key_event, wait_focus_settled_for_keys


# ---------------------------------------------------------------- the player's hand
#
# The bots share one cursor. Every move any bot makes is noted here (the point
# it aimed at, and the position read back right after: absolute moves can
# arrive a moment later, and a display scale can make the read-back differ
# from the aim). A cursor that is far from both was moved by the player: a
# click sent now would land where the player's cursor is, not where the bot
# aimed (on the world: the character walks off; in the jigsaw: the wrong
# cell). The click is never sent while the hand moves the mouse: the bot
# watches the cursor. A bump (the cursor stops again within USER_ACTIVE_TIME)
# is put right: the cursor goes back and the click goes out as planned. A
# player who keeps using the mouse for USER_ACTIVE_TIME pauses every bot
# (``set_user_input_hook``), as with F5.

USER_MOVE_TOLERANCE = 6          # px: rounding of absolute moves, never a hand
USER_ACTIVE_TIME = 2.0           # s of mouse use before every bot pauses
USER_GAP = 1.5                   # s: moves further apart start a new stretch of use
USER_STILL = 0.3                 # s without a move: the hand has left the mouse (a bump is over)
MODIFIER_WAIT = 2.0              # s a click waits for the player to let go of Shift / Alt
COVER_WAIT = 2.0                 # s a click waits for a notification over its point to go
CHECK_USER_INPUT = True          # the GUI's "Pause everything when I move the mouse"

_cursor_lock = threading.Lock()
_aimed = None                    # (x, y) the last bot move aimed at
_read_back = None                # (x, y) the cursor read right after that move
_move_seq = 0                    # counts the bots' moves (a watch tells them from the hand)
_motion_first = None             # perf_counter of the first and the last move of the hand
_motion_last = None              # in the current stretch of use
_user_input_hook: Optional[Callable[[str], None]] = None


def set_user_input_hook(hook: Optional[Callable[[str], None]]) -> None:
    """``hook(why)`` pauses every bot when the player takes the mouse. It is
    called on the bot's thread and must take effect at once (set the pause
    flags), the screen can follow later."""
    global _user_input_hook
    _user_input_hook = hook


def forget_cursor() -> None:
    """At a start or resume: where the cursor is now is the player's doing
    and fine; only moves after the bots' next move count."""
    global _aimed, _read_back, _motion_first, _motion_last
    with _cursor_lock:
        _aimed = _read_back = None
        _motion_first = _motion_last = None


def _far(a, b) -> bool:
    return (b is None or abs(a[0] - b[0]) > USER_MOVE_TOLERANCE
            or abs(a[1] - b[1]) > USER_MOVE_TOLERANCE)


def _modifiers_held() -> set:
    fn = getattr(platforms.native, "modifiers_held", None) if platforms.native else None
    if fn is None:
        return set()
    try:
        return fn() or set()
    except Exception:
        return set()


def _key_label(key) -> str:
    name = getattr(key, "name", None)
    if name:
        return str(name)
    char = getattr(key, "char", None)
    return repr(char) if char is not None else repr(key)


class Humanizer:
    """Per-bot input humanizer. Construct once, reuse for all inputs."""

    def __init__(self, enabled: bool, keyboard_controller=None, mouse_backend=None):
        self.enabled = bool(enabled)
        self.keyboard_controller = keyboard_controller
        self.mouse = mouse_backend or PyAutoGuiMouseBackend()
        # Diagnostics: the bot sets these so every input event can be logged
        # with its window tag and window-relative coordinates.
        self.diag_tag = None
        self.window_rect = None   # callable -> (left, top, width, height)
        self._last_move = None
        # Called before every cursor move and click (None: no check). A bot
        # sets it to stop sending input the moment it is paused or stopped:
        # the gate raises, and the action is not sent.
        self.gate = None
        # Keys: called right before a key goes down, after the wait for a
        # focus switch to settle (None: always sent). False: the key is not
        # sent (a bot stopped during that wait sends nothing new).
        self.key_gate = None
        # Clicks: cover_check(x, y) -> title of another window a click at
        # that screen point would reach (a notification or overlay drawn over
        # the game), or None. on_covered(title) is told when a click is not
        # sent because of it.
        self.cover_check = None
        self.on_covered = None

    def _where(self, x, y) -> str:
        """'screen=(x,y) win=(x,y)' for the diagnostic log."""
        text = f"screen=({int(x)},{int(y)})"
        try:
            if self.window_rect is not None:
                left, top, w, h = self.window_rect()
                rx, ry = int(x) - left, int(y) - top
                inside = 0 <= rx < w and 0 <= ry < h
                text += f" win=({rx},{ry}){'' if inside else ' OUTSIDE the window'}"
        except Exception:
            diag.exc("window rect for log", tag=self.diag_tag)
        return text

    def _act(self, msg: str) -> None:
        diag.log("ACTION", f"{msg} via {getattr(self.mouse, 'name', type(self.mouse).__name__)}",
                 tag=self.diag_tag, depth=1)

    # ---------------- Mouse ----------------

    def move_to(self, x: float, y: float) -> None:
        """Move cursor directly to (x, y)."""
        if self.gate is not None:
            self.gate()
        self._check_hand("move")
        if diag.ENABLED:
            self._last_move = (x, y)
            self._act(f"move_to {self._where(x, y)}")
        self._move(x, y)

    def _move(self, x: float, y: float) -> None:
        """The move itself, noted as the bots' own (see USER_MOVE_TOLERANCE)."""
        global _aimed, _read_back, _move_seq
        self.mouse.move_to(x, y)
        if not CHECK_USER_INPUT:
            return
        try:
            pos = self.mouse.position()
            back = (int(pos[0]), int(pos[1]))
        except Exception:
            back = None
        with _cursor_lock:
            _aimed, _read_back = (int(x), int(y)), back
            _move_seq += 1

    def _moved_by_player(self) -> Optional[tuple]:
        """The cursor position when it is far from where the bots last put
        it (moved by the player), else None."""
        if not CHECK_USER_INPUT:
            return None
        with _cursor_lock:
            aimed, back = _aimed, _read_back
        if aimed is None:
            return None
        try:
            pos = self.mouse.position()
            now = (int(pos[0]), int(pos[1]))
        except Exception:
            return None
        if _far(now, aimed) and _far(now, back):
            return now
        return None

    def _player_using_mouse(self) -> bool:
        """The cursor was found where no bot put it. Watches the hand (no
        input is sent meanwhile): True once the player has been moving the
        mouse for USER_ACTIVE_TIME (moves less than USER_GAP apart, also
        across several clicks, count as one stretch); False as soon as the
        cursor stays still for USER_STILL: a bump or a nudge, which the
        caller puts right. A move by another bot ends the watch (False): the
        cursor is the bots' again."""
        global _motion_first, _motion_last
        now = time.perf_counter()
        with _cursor_lock:
            if _motion_last is None or now - _motion_last > USER_GAP:
                _motion_first = now
            _motion_last = now
            seq = _move_seq
        try:
            pos = self.mouse.position()
            prev = (int(pos[0]), int(pos[1]))
        except Exception:
            return False
        still_since = now
        while True:
            with _cursor_lock:
                if _move_seq != seq:
                    return False
                first, last = _motion_first, _motion_last
            if first is None or last is None:
                return False            # a resume in between (forget_cursor)
            if last - first >= USER_ACTIVE_TIME:
                return True
            if time.perf_counter() - still_since >= USER_STILL:
                return False
            if self.gate is not None:
                self.gate()             # paused or stopped meanwhile: nothing more is sent
            time.sleep(0.05)
            try:
                pos = self.mouse.position()
                cur = (int(pos[0]), int(pos[1]))
            except Exception:
                return False
            if cur != prev:
                t = time.perf_counter()
                with _cursor_lock:
                    if _motion_last is not None:
                        _motion_last = t
                still_since, prev = t, cur

    def _player_took_over(self, why: str) -> None:
        """Pauses every bot (once until the resume), then lets the gate end
        a jigsaw round at once."""
        forget_cursor()
        diag.log("DECISION", f"the player took over: {why}", tag=self.diag_tag, depth=2)
        hook = _user_input_hook
        if hook is not None:
            try:
                hook(why)
            except Exception:
                diag.exc("user input hook", tag=self.diag_tag)
        if self.gate is not None:
            self.gate()

    def _point_reaches_game(self) -> bool:
        """A topmost window (a Windows notification in the bottom right, over
        the inventory; an overlay) takes a click though the game is the
        foreground window. Waits up to COVER_WAIT for it to go; False: the
        click is not sent."""
        try:
            pos = self.mouse.position()
            x, y = int(pos[0]), int(pos[1])
        except Exception:
            return True
        title = self.cover_check(x, y)
        if not title:
            return True
        deadline = time.perf_counter() + COVER_WAIT
        while title and time.perf_counter() < deadline:
            time.sleep(0.1)
            title = self.cover_check(x, y)
        if not title:
            return True
        diag.log("ACTION", f"click NOT SENT: {title!r} covers the game at ({x},{y})", tag=self.diag_tag, depth=3)
        if self.on_covered is not None:
            try:
                self.on_covered(title)
            except Exception:
                diag.exc("on_covered", tag=self.diag_tag)
        return False

    def _check_hand(self, what: str) -> None:
        """Before a bot move: was the cursor moved since the bots' last one?"""
        now = self._moved_by_player()
        if now is None:
            return
        with _cursor_lock:
            aimed = _aimed
        if self._player_using_mouse():
            self._player_took_over(f"the mouse was used for {USER_ACTIVE_TIME:.0f} s (cursor at {now} before "
                                   f"a {what}, the bots left it at {aimed})")
        else:
            diag.log("ACTION", f"cursor bumped to {now} before a {what} (the bots left it at {aimed}): "
                               f"the move puts it right, no pause", tag=self.diag_tag, depth=2)

    def _safe_to_press(self) -> bool:
        """Right before a button goes down: the cursor is still where the
        bot aimed, and the player holds no Shift / Alt (Shift + click splits
        a stack in the game). A cursor the player moved is aimed again once;
        False: the click is not sent."""
        if not CHECK_USER_INPUT:
            return self.cover_check is None or self._point_reaches_game()
        for _ in range(int(USER_ACTIVE_TIME / USER_STILL) + 4):
            now = self._moved_by_player()
            if now is None:
                break
            with _cursor_lock:
                aimed = _aimed
            if aimed is None:
                return False
            if self._player_using_mouse():
                self._player_took_over(f"the mouse was used for {USER_ACTIVE_TIME:.0f} s (cursor at {now} at "
                                       f"a click aimed at {aimed})")
                diag.log("ACTION", "click NOT SENT: the player is using the mouse", tag=self.diag_tag, depth=2)
                return False
            # A bump: never sent where the player's cursor is; aimed again
            diag.log("ACTION", f"cursor bumped to {now} at a click aimed at {aimed}: put back, no pause",
                     tag=self.diag_tag, depth=2)
            self._move(*aimed)
            time.sleep(0.05)
        else:
            diag.log("ACTION", "click NOT SENT: the cursor keeps leaving its aim", tag=self.diag_tag, depth=2)
            return False
        if self.cover_check is not None and not self._point_reaches_game():
            return False
        held = _modifiers_held()
        if held:
            deadline = time.perf_counter() + MODIFIER_WAIT
            while held and time.perf_counter() < deadline:
                time.sleep(0.03)
                held = _modifiers_held()
            if held:
                self._player_took_over(f"{'+'.join(sorted(held))} held on the keyboard at a click")
                diag.log("ACTION", f"click NOT SENT: {'+'.join(sorted(held))} held", tag=self.diag_tag, depth=2)
                return False
        return True

    def glide_to(self, x: float, y: float, duration: float) -> None:
        """Moves the cursor to (x, y) in a few steps over ``duration`` seconds
        instead of one jump. A game reads the cursor once per frame: after a
        jump it may only notice the new place frames later, and the button
        under the cursor is not "hovered" yet when the click comes. A plain
        ``move_to`` when ``duration`` is 0, the start is unknown or the
        distance is a few pixels."""
        if self.gate is not None:
            self.gate()
        start = None
        if duration > 0:
            try:
                pos = self.mouse.position()
                start = (float(pos[0]), float(pos[1]))
            except Exception:
                start = None
        if start is not None:
            dx, dy = float(x) - start[0], float(y) - start[1]
            dist = (dx * dx + dy * dy) ** 0.5
            steps = int(max(2, min(8, dist // 30)))
            if dist >= 4:
                self._check_hand("glide")
                for i in range(1, steps):
                    t = i / steps
                    t = 1.0 - (1.0 - t) * (1.0 - t)   # ease out: slows down onto the target
                    self._move(start[0] + dx * t, start[1] + dy * t)
                    time.sleep(duration / steps)
                if diag.ENABLED:
                    diag.trace("ACTION", f"glide from ({int(start[0])},{int(start[1])}) in {steps} steps "
                                         f"over {duration * 1000:.0f} ms", tag=self.diag_tag, depth=1)
        self.move_to(x, y)

    def click(self, button: str = "left", hold: Optional[float] = None) -> None:
        """Single click.

        When humanization is enabled, hold duration is randomized: if `hold` is
        given, it's used as the center value (±40%); otherwise a default 35-85ms
        range is used.

        When humanization is disabled, behavior depends on `hold`:
        - hold is None → instant pyautogui.click (current/legacy behavior)
        - hold is given → explicit mouseDown + sleep(hold) + mouseUp, so callers
          that need a guaranteed hold duration (e.g. game UI overlays that
          require the down-event to be visible long enough) keep working.
        """
        if self.gate is not None:
            self.gate()
        if not self._safe_to_press():
            return
        if diag.ENABLED:
            at = self._where(*self._last_move) if self._last_move else "at current cursor"
            self._act(f"click {button} hold={'instant' if hold is None and not self.enabled else hold} "
                      f"humanized={self.enabled} last_move {at}")
        if not self.enabled and hold is None:
            try:
                self.mouse.click(button=button)
            finally:
                note_click_event()
            return

        if not self.enabled:
            duration = hold
        elif hold is None:
            duration = random.uniform(0.035, 0.085)
        else:
            duration = hold * random.uniform(0.6, 1.4)

        self.mouse.mouse_down(button=button)
        try:
            if duration and duration > 0:
                time.sleep(duration)
        finally:
            try:
                self.mouse.mouse_up(button=button)
            finally:
                note_click_event()

    def mouse_down(self, button: str = "left") -> bool:
        """False when the press was not sent (see _safe_to_press)."""
        if self.gate is not None:
            self.gate()     # never gates mouse_up: a pressed button is always released
        if not self._safe_to_press():
            return False
        if diag.ENABLED:
            self._act(f"mouse_down {button}")
        self.mouse.mouse_down(button=button)
        return True

    def mouse_up(self, button: str = "left") -> None:
        if diag.ENABLED:
            self._act(f"mouse_up {button}")
        try:
            self.mouse.mouse_up(button=button)
        finally:
            note_click_event()

    # ---------------- Sleeps ----------------

    def sleep(self, seconds: float, jitter_ratio: float = 0.25) -> None:
        """Sleep with optional humanizing jitter (±jitter_ratio of base when enabled)."""
        if not self.enabled or seconds <= 0:
            if diag.ENABLED:
                diag.trace("ACTION", f"sleep {seconds * 1000:.0f} ms", tag=self.diag_tag, depth=1)
            time.sleep(seconds)
            return
        spread = seconds * jitter_ratio
        actual = max(0.0, seconds + random.uniform(-spread, spread))
        if diag.ENABLED:
            diag.trace("ACTION", f"sleep {actual * 1000:.0f} ms (base {seconds * 1000:.0f} ms, jittered)",
                       tag=self.diag_tag, depth=1)
        time.sleep(actual)

    # ---------------- Keyboard ----------------

    def key_press(self, key) -> bool:
        """Press a pynput key (no release). Pass-through; jitter belongs in
        surrounding sleeps. Returns False when the key was not sent (no
        keyboard, or key_gate said no)."""
        if self.keyboard_controller is None:
            diag.log("ACTION", f"key_press {_key_label(key)} NOT SENT: no keyboard", tag=self.diag_tag, depth=1)
            return False
        self._settle_for_keys()
        if self.key_gate is not None and not self.key_gate():
            diag.log("ACTION", f"key_press {_key_label(key)} NOT SENT: key gate", tag=self.diag_tag, depth=1)
            return False
        if diag.ENABLED:
            diag.log("ACTION", f"key_press {_key_label(key)}", tag=self.diag_tag, depth=1)
        try:
            self.keyboard_controller.press(key)
        finally:
            note_key_event()
        return True

    def key_release(self, key) -> None:
        if self.keyboard_controller is None:
            return
        if diag.ENABLED:
            diag.log("ACTION", f"key_release {_key_label(key)}", tag=self.diag_tag, depth=1)
        try:
            self.keyboard_controller.release(key)
        finally:
            note_key_event()

    def _settle_for_keys(self) -> None:
        """A key sent right after a focus switch can reach the window that
        had the focus before (see utils.KEY_AFTER_SWITCH)."""
        waited = wait_focus_settled_for_keys()
        if waited and diag.ENABLED:
            diag.log("ACTION", f"waited {waited * 1000:.0f} ms after the focus switch before the key",
                     tag=self.diag_tag, depth=2)

    def tap_key(self, key, hold: float = 0.025) -> bool:
        """Press + release a key with a humanized hold duration when enabled.
        Returns False when the key was not sent (see key_press)."""
        if self.keyboard_controller is None:
            diag.log("ACTION", f"tap_key {_key_label(key)} NOT SENT: no keyboard", tag=self.diag_tag, depth=1)
            return False
        held = random.uniform(hold * 0.7, hold * 1.6) if self.enabled else hold
        self._settle_for_keys()
        if self.key_gate is not None and not self.key_gate():
            diag.log("ACTION", f"tap_key {_key_label(key)} NOT SENT: key gate", tag=self.diag_tag, depth=1)
            return False
        try:
            self.keyboard_controller.press(key)
            time.sleep(held)
        finally:
            # Released whatever happened in between: a key left down keeps
            # repeating into the game.
            try:
                self.keyboard_controller.release(key)
            finally:
                note_key_event()
        if diag.ENABLED:
            diag.log("ACTION", f"tap_key {_key_label(key)} held {held * 1000:.0f} ms via "
                               f"{type(self.keyboard_controller).__name__}", tag=self.diag_tag, depth=1)
        return True


# Module-level fallback singleton: used by call sites that don't yet have a
# bot-attached Humanizer (e.g. early-startup helpers). Defaults to disabled
# to preserve current behavior. Bots construct their own per-instance.
_default = Humanizer(enabled=False)


def default() -> Humanizer:
    return _default
