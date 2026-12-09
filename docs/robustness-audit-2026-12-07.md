# Robustness audit 2026-12-07: what the bots don't expect

Scope: the fishing loop (minigame and classic), the item handling, the quick
skips, the jigsaw rounds, the input layer and the GUI's stop handling. The
question was: which game or desktop events can happen while the bot runs that
the code doesn't account for?

Earlier audits (loop, full, second, chaos rounds 1-13, perf) already hardened
the in-game dialog races, invites, slow clients, late pieces, stale frames and
drops. Their fixes and their rejected items aren't repeated here. Each finding
says how it is backed: **code** (the gap is there in the code, the effect
follows from it) or **game** (it also depends on game behavior that hasn't been
captured yet).

**Status (2026-12-07, later):** H2, H3 and M1–M6 are fixed, each with a sim
test that fails without the fix (`tests/test_robustness_audit.py`, M1 in
`tests/test_review_fixes.py`). H1 was left as is: the user doesn't see it as a
problem. U1 and U2 still need the rig. Nothing has been tried in the real game
yet. See "What was done" at the end.

## High: can cost bait, items or the account while the player is away

### H1. Any cinematic quest dialog is answered as if it were the Golden Tuna (code + game)

`_handle_quest_dialog` (`src/fishing_bot.py:2425`) knows a dialog by its shape
only (black bars, board, answer bars), whenever it shows up: at the start,
before each cast, after a miss, on resume. Then:

- 3 bars: clicks the configured tuna choice (default: the 2nd),
- 2 bars: clicks the first one ("confirm", `:2477`),
- 1 bar: clicks OK.

Nothing checks that a minigame was just won, and the tuna only ever comes right
after one. Any other quest that opens by itself with that look gets an answer:
an anti-bot or captcha quest on a private server (often 2-3 choices; a wrong
answer means a kick or a ban), a GM "are you there?" question, or an event
"teleport? yes/no". The 2-bar case clicks Yes on whatever is asked.

Fix: answer only within a few seconds of a minigame's end (the tuna shows
1-2 s after the won game). Any other time, pause with an alert (see H2) and
leave the dialog alone. Low risk: the tuna's real timing is in the existing
fixtures and diags.

### H2. No alert when a bot stops on an error or the jigsaw pauses itself (code)

The only sound is the "all windows out of bait" alert
(`_maybe_play_no_bait_alert`, `src/qt_gui.py:7334`), plus the chime when the
player presses F5. Stops for quest dialog, game screen lost, drops failing,
inventory full, false detection or no bite, and every jigsaw `_pause(...)`
(`src/jigsaw_bot.py:4669`: puzzle not found, piece stuck, foreign dialog,
crate didn't open, full board), are silent. They only show in the window
row. A player who is away keeps a stopped or paused client for hours, and a
GM check or captcha (H1) goes unanswered.

Fix: a setting (on by default) to play a sound, and on Windows show a
notification, on any stop that isn't manual or bait-depleted, and on any
jigsaw self-pause.

### H3. Being moved away from the water is blamed on the bait (code)

Each miss is counted against the bait key. After 2 misses
`_game_screen_still_there` (`:6239`) only checks that the **inventory** is
still visible. After 5 misses (3 in classic) `adjust_bait_tier` (`:4135`)
writes the key off. That only happens after a bite has been seen once in the
session (`:6311`); after that, every key is written off in turn, then comes
"Bait used up" and the out-of-bait sound.

Anything that stops casts while the inventory stays open leads there:

- the character was moved: a stray left click on the world (see M3; also the
  drop's ground click when nothing is held), knockback from a mob or a PvP
  skill, a GM or event teleport, a server pull-back after lag,
- a window that eats keys is open: the chat input (opened with Enter by the
  player before resuming), the Esc system menu, a shop or a trade window,
- the rod was unequipped, or the weapon was swapped by the player while paused.

A write-off is also permanent: `adjust_bait_tier` only goes down. After one
false write-off (a lag spike giving 5 misses in a row, say) that key's bait is
never used again, and the bot stops with bait left.

Fix:
1. Before writing a key off, compare the world around the character with the
   look at the last bite (`_clear_view` / `_gray_window` already exist). A big
   change means the character moved or a window is open: stop with that
   reason, not a write-off.
2. When the last key is written off, try each earlier key once before
   stopping as "Bait used up".
3. (bigger) Read the bait quickslot count from the screen: it would make bait
   tracking closed-loop.

## Medium

### M1. Letter keys go out as characters on Windows (code)

`game_key` (`:74`) sends top-row digits as virtual keys, because a character
missing from the layout goes out as a Unicode packet the game ignores. Letters
aren't covered: the mount key (Ctrl+letter, `MOUNT_KEYS = LETTER_KEYS`) and a
letter cast key (`CAST_KEYS`) go through pynput as characters. On a layout
without that Latin letter (Russian, Greek, Arabic, Hebrew, ...), pynput's
VkKeyScan fails and it sends Unicode. Then the quick skip and the dismount
recovery do nothing, and a letter cast key can't cast (and the misses lead to
H3).

Fix: in `game_key`, send `a`-`z` as VK 0x41-0x5A on Windows, the same way the
digits are already handled. Low risk.

### M2. No check that the bot can send input to the game (code)

The README says "run as administrator", but nothing checks it. When the game
(or its launcher or patcher) runs elevated and the bot doesn't, Windows UIPI
drops every key and click silently, while the focus and the captures still
work. The player gets a misleading "no bite seen, is there bait on key 1?"
stop, or jigsaw "crate did not open" pauses.

Fix: at start, check whether the game process is elevated (OpenProcess on its
pid, or TokenElevation) against the bot's own token. Refuse to start with
"start the bot as administrator".

### M3. The player touching the mouse or keyboard while the bots run (code)

No click checks that the cursor is still where the bot put it. The jigsaw's
`_press` (`src/jigsaw_bot.py:4411`) hovers about 100 ms, then clicks wherever
the cursor is (`:4424`); the fishing `_ui_click`, the drops and the armor
right-click (`src/fishing_bot.py:4563`) work the same way. A nudge of the mouse
in that time puts the click somewhere else: in fishing, on the world (the
character walks away, then H3), on the wrong slot, or on the wrong button of a
dialog; in the jigsaw, the piece lands on the wrong cell. Physical modifiers
are passed through too: Shift held while the bot picks an item up opens the
split-stack dialog.

Fix: right before each press, read `mouse.position()` (every backend has it).
Off the target by more than a few px means the player moved the mouse:
cancel that click and pause all bots ("you moved the mouse: paused, F5 to
resume"). On Windows, also skip the click while GetAsyncKeyState shows a
physical Shift, Ctrl or Alt held.

### M4. Fishing doesn't look for an item on the cursor at start or resume (code)

The jigsaw checks the hand after a resume (`_check_hand`). Fishing doesn't: a
player who pauses, moves items and resumes holding one gets the bot's first
inventory click on top of it. A pickup click then swaps their item into the
fish's slot. The empty-slot "held probe" the drops already use
(`_held_probe_slot`) could check it before the startup scan and on resume.

### M5. Armor quick skip right-clicks whatever is in the armor slot (code)

`_armor_quickskip` checks the page tab, not the slot. If the spare armor isn't
at `armor_slot_pos` any more (moved by the player while paused, or the swap
put the worn one elsewhere), every quick skip right-clicks whatever is there
now. That means a potion drunk, a fish opened or a bait fish put on the rod,
once per cast. An empty slot just costs the skip.

Fix: before the right-click, refuse when the slot reads empty or as a known
fish or bait template (`_item_in_slot` exists). After two refusals, fall back
to waiting and tell the player once.

### M6. Topmost windows over the game take the clicks (code)

`_focus` only checks that the game window is in front. Topmost windows sit
above it anyway: Windows notifications (bottom right, over the inventory),
the Discord, Steam or Game Bar overlays, a volume popup. A click there goes to
that window and opens it. The drop guards catch the effect after the fact
("drops keep failing"); jigsaw clicks are just lost.

Fix: on Windows, check that `WindowFromPoint(target)`'s root window is the
game before each press. Otherwise wait and retry, and pause after a few
seconds.

## Needs a capture or a rig test first

- **U1. Death.** `STOP_GAME_SCREEN_LOST` assumes death removes the inventory
  (docstring at `:6241`). If the client keeps the inventory open behind the
  restart dialog, death leads to H3 (false write-offs). Rig: kill the
  character mid-run (GM `/kill` or a mob) in a chaos module.
- **U2. Crowded spot drops.** The default ground point is the window center,
  which is the character (`:2887`). With another player standing on the
  character, the held fish is dropped onto them, which may start a trade or a
  give instead of the drop dialog. The guards put the fish back
  ("drops keep failing"), so it is safe, but a short note in the Drop
  setup help would explain the stop.

## Checked and fine

Disconnect or login screen (inventory gone, stops after 2 misses); client
crash or closed window; minimized window (restored before input); black or
failed capture (outage handling); window resize (strip re-read, kept slots
dropped); Ctrl or keys left down after an error (released in `finally`);
pyautogui fail-safe off; the diag log, image and recording sizes capped; the
learning lists bounded (deques, trimmed lists); unknown catches kept, never
dropped; drop identity re-checked at 0.90 before any drop; Golden Tuna with
0 or 4+ bars stops; jigsaw puzzle gone, disconnect, inventory full, no
crates; Quit waits for an action in progress.

## Suggested order (original)

1. H1 + H2: small changes, and they close the account-risk paths.
2. M1, M2: a few lines each, and they remove whole classes of silent failure.
3. H3 (scene check before a write-off, retry the earlier keys), M3 (cursor
   check plus auto-pause).
4. M4, M5, M6, then the U1 rig test.

Each fix gets a sim test that fails without it, following the earlier audits'
rule.

## What was done

| Item | Fix | Tests |
|---|---|---|
| H1 | Not changed (user decision). | — |
| H2 | A stop on an error, and a jigsaw pause the bot decides itself, sound the alert and show a tray message once, even when several windows stop together. A manual stop or bait running out stays quiet. | `ProblemAlertTests` |
| H3 | Before writing a key off as empty, the bot compares the view around the character with the one at the last bite. When it changed (moved, teleported, covered), it stops without writing anything off. Misses right after a key was written off cost that one key at most, and a key written off with bait left is tried again before the stop (2 misses end the retry, so a really empty key costs little; found on the rig). | `MissesNotFromBaitTests` |
| M1 | Letter keys (mount and cast) go out as virtual keys on Windows, like the digits, so non-Latin keyboard layouts work. | `test_letters_go_out_as_virtual_keys_on_windows`, `test_the_mount_key_goes_through_game_key` |
| M2 | Start refuses when the game runs elevated and the bot doesn't, and says to run it as administrator. | `InputBlockedTests` |
| M3 | Before each move and click the cursor is checked against where the bot put it. If it moved, nothing is sent while the hand moves: a bump (the cursor stops within 2 s) is put back and the click goes out as aimed, no pause; using the mouse for 2 s (moves less than 1.5 s apart add up) pauses every window (F5 resumes). Held Shift/Alt is waited out. Setting "Pause everything when I move the mouse" (on by default). | `PlayersHandTests` |
| M4 | Fishing checks for an item on the cursor at start and at every resume, with an empty-slot probe, and refuses to go on with one. | `ItemOnCursorTests` |
| M5 | Armor quick skip right-clicks the armor slot only when the armor is still there; an empty slot or another item there is logged once and the animation is waited out. | `ArmorSlotTests` |
| M6 | A click whose point lies under another topmost window (notification, overlay) waits up to 2 s for it to go, otherwise it is not sent. | `CoveredClickTests` |

Found by the real-client rig during the 2.1.0 release run and fixed: the
grip a window proved for 3-wide pieces (Z, special) was shared by all windows
since 894ebe6, so a window on a server that grips the other way no longer tried
the other grip and discarded its piece. Proven grips are per window now; the
aim corrections stay shared (`test_each_window_proves_its_own_grip`).

### Translations

The GUI, the help and the bots' messages are translated into Portuguese,
Spanish, Turkish, Italian, Dutch, German, French, Romanian and Polish (plus
English). The diagnostic log stays English. The language is chosen in Settings →
Appearance ("Automatic" follows the system); a change applies after a restart.

- `src/i18n.py`: `tr()` for GUI text, `T()` for bot messages (English in the
  diag log, translated where the GUI shows it), `N_()` to mark table texts.
- `src/locales/<code>.json`: catalogs keyed by a hash of the English text.
- `tools/i18n_catalog.py`: `extract`, `check`, `missing <lang>`,
  `merge <lang> FILE`, `prune`. `tests/test_i18n.py` fails when a text has no
  translation or a translation drops a placeholder.
- Fish and item names are not translated (they are the game's names).
- `FISHBOT_LANGUAGE=de` forces a language; `tools/readme_screenshots.py`
  honours it to check that the texts fit.
