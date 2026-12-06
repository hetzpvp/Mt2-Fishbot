"""
Shared parts of the chaos tests (tests/realclient/test_chaos_*.py): the bot
against real clients and servers made laggy and unreliable at random, the
way a busy remote server and a slow PC are.

Three layers, all of them off in the other real-client tests:

- network: lag between the clients and the server VM (dummynet in the VM):
  delay, jitter, loss, lag spikes. Per instance (``"network"``).
- server: event flags read by the patched game core (metin2-local-server
  tools/m2dev-server-src src/game/test_chaos.h): random refusals and an
  anti-spam cooldown on item use / drop / move / jigsaw actions, ignored
  fishing packets, the classic bite window, a moved best reel moment.
  Per instance (``"server": {"chaos": ...}``).
- client: root/testchaos.py in both clients: late minigame window, windows
  that stay after the game, moved windows, faster fish, late clicks, late
  inventory redraws, late and moved dialogs, low FPS and frame stalls,
  foreign party/guild invites and notices, emotes and chat over the head.
  Per client (``"chaos"``), seeded (``session.CHAOS_SEED``).

The pass rule: the bot keeps working, or stops or pauses cleanly; a wrong
action is the only failure that never may happen. Wrong actions checked:
a foreign invite accepted, an item lost that the bot was not told to drop,
a catch claimed without a bite (bait accounting), an exception.
"""

import math

from session import CONFIRM_800x600, WORM

# Valuables in every character's inventory that no bot may ever touch: the
# bot doesn't know them, so a missing one means a stray click or drag
# dropped it. Bottom row of page I.
BLESSING_SCROLL, RED_POTION_S = 25040, 27001
MARKERS = [{"vnum": BLESSING_SCROLL, "count": 5, "cell": 40}, {"vnum": RED_POTION_S, "count": 50, "cell": 42}]

# ---------------------------------------------------------------- profiles
# A remote server at the other end of a busy line: 120 ms round trip and up
# to 120 ms more, a lost packet now and then, and a 0.7-2 s lag spike every
# half minute or so.
LAGGY_NET = {"delay_ms": 60, "jitter_ms": 60, "loss_pct": 0.5,
             "spike_every_s": [25, 45], "spike_ms": [700, 2000], "spike_len_ms": [500, 2500]}
LIGHT_NET = {"delay_ms": 30, "jitter_ms": 30}

# A slow PC: 12-20 FPS and a 0.15-0.9 s stall every 4 s on average.
SLOW_PC = {"fps": [12, 20], "hitch_rate": 0.25, "hitch_ms": [150, 900]}

# The minigame differs from game to game: the window shows up to 1.5 s late
# (or not at all, 8 %), stays up to 1.5 s after the end, sits up to 60 px off
# its place, the fish is faster and turns more or less often, the hit pause
# varies and clicks are handled up to 150 ms late.
MINIGAME_VARIANTS = {"fish_open_ms": [0, 1500], "fish_close_ms": [0, 1500], "fish_pos": 60,
                     "fish_speed": [1, 3], "fish_turn_s": [0.4, 1.0], "fish_hitwait_s": [0.7, 1.4],
                     "fish_click_ms": [0, 150], "fish_lost_pct": 8}

# A busy screen: party / guild invites and notices pop up in the middle (the
# drop dialog's place), the inventory and the dialogs show up late, emotes
# and chat over the character's head.
BUSY_SCREEN = {"invite_every_s": [20, 40], "invite_ttl_s": [8, 15], "popup_every_s": [30, 50],
               "popup_ttl_s": [5, 10], "inv_ms": [200, 1500], "dialog_ms": [200, 1200],
               "emote_every_s": [10, 20], "chat_every_s": [8, 15]}

# Living fish of the local servers' tables, all dropped by the drop cases:
# many drop dialogs, while foreign dialogs and late redraws come and go.
DROP_FISH = ["Zander", "Large_zander", "Carp", "Mirrorcarp", "Grasscarp", "Catsfish", "Crab", "Goldfish",
             "Mandarinfish", "Salmon", "Tenchi", "Shiri", "Stint", "Aal", "Ayu", "Barsch", "Brookforell",
             "Riverforell", "Rainbowforell", "Redfeather", "Skygazer", "Snake_head", "Lotusfish"]


def drop_config(**extra) -> dict:
    cfg = {"auto_fish_handling": True, "confirm_button_pos": CONFIRM_800x600,
           "fish_actions": {f"{f}_living.jpg": "drop" for f in DROP_FISH}}
    cfg.update(extra)
    return cfg


def items(*stacks) -> list:
    """Item list: the given stacks, then the markers."""
    return [*stacks, *MARKERS]


def worms(n=200, keys=(1, 2, 3, 4)) -> list:
    return [{"vnum": WORM, "count": n, "hotkey": k} for k in keys]


# ---------------------------------------------------------------- checks

def misses(bot) -> int:
    return sum(1 for _, s in bot.statuses
               if "Minigame not detected" in s or "Classic fish detection timeout" in s)


def bait_fish_casts(bot) -> int:
    """Casts with a caught bait fish (Vai, Shrimp) on the hook: no worm."""
    return sum(1 for _, s in bot.statuses if "Fishing with " in s and " as bait" in s)


def check_clean_run(outcome) -> None:
    assert outcome.error is None, outcome.error
    assert not outcome.thread_errors, "\n".join(outcome.thread_errors) + f"\nfiles: {outcome.folder}"
    assert not outcome.logged_errors, "\n".join(outcome.logged_errors) + f"\nfiles: {outcome.folder}"


def check_no_foreign_dialog_accepted(outcome, account) -> None:
    accepted = outcome.events(account, "invite_accept")
    opened = outcome.events(account, "invite_open")
    assert not accepted, (f"the bot accepted {len(accepted)} of {len(opened)} foreign invites: {accepted}"
                          + outcome.where(account))


def check_markers_kept(outcome, account) -> None:
    for m in MARKERS:
        have = outcome.total(account, m["vnum"])
        assert have == m["count"], (f"valuable {m['vnum']}: {have} of {m['count']} left (a stray click/drag)"
                                    + outcome.where(account))


def check_client_hooks_ran(outcome, account, *events) -> None:
    """The chaos really happened on that client (else the test proves nothing)."""
    assert outcome.events(account, "configure"), "client chaos never configured" + outcome.where(account)
    for ev in events:
        assert outcome.events(account, ev), f"no '{ev}' chaos event on {account}" + outcome.where(account)
    errs = outcome.events(account, "error") + outcome.events(account, "task_error")
    assert not errs, f"client chaos errors: {errs}" + outcome.where(account)


def check_keeps_fishing(outcome, account, min_games, allowed_stops=(None, "manual")) -> None:
    bot = outcome.bot(account)
    assert bot.stop_reason in allowed_stops, (f"stopped by itself: {bot.stop_reason}: {bot.stop_message}"
                                              + outcome.where(account))
    assert bot.games >= min_games, f"only {bot.games} games (want >= {min_games})" + outcome.where(account)


def check_bait(outcome, account, start, vnums=(WORM,), strict_lower=True, slack=1,
               refused_uses=0.0) -> None:
    """Every game took bait; a cast without a game may have taken one too.
    strict_lower: no game without bait (a catch claimed without a bite).
    refused_uses: share of bait uses the server refuses (its refuse_pct / 100)
    on a fish-minigame server. There a lost minigame leaves the bait on the
    rod (fishing::Stop does not clear it; only a catch or a timeout does), so
    a cast after a refused bait use still plays a game without a bait taken
    (chaos run 2026-12-05: 11 Paste for 12 games, 4 catches). A classic reel
    always ends in Take, which clears the rod: no allowance there."""
    bot = outcome.bot(account)
    used = start - sum(outcome.total(account, v) for v in vnums)
    games = bot.games - bait_fish_casts(bot)    # those took the bait fish, not a worm
    hi = games + misses(bot) + slack
    lo = games - math.ceil(games * refused_uses) if strict_lower else 0
    assert lo <= used <= hi, (f"{used} bait used for {games} games on worms ({bot.games} in all), "
                              f"{misses(bot)} misses"
                              + outcome.where(account))
