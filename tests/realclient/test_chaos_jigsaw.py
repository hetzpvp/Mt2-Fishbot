"""Chaos: the fishing jigsaw (fish instance, event on) through a laggy line
on a strict server: 10 % of box use / piece placements refused at random (a
refused piece comes back to the cursor, like "does not fit"), a 400 ms
anti-spam cooldown, 120 ms round trip + jitter + lag spikes.

- admin   only the lag and the server
- admin2  dialogs ("Open this box?", "Place the piece here?") show up to
          1.5 s late, the server's answers (piece on the cursor, piece
          placed) are handled up to 1.2 s late. (Not moved: the game centres
          its question dialogs; moved 30 px in round 1, the Yes was missed
          and the bot paused with "check the Confirm coordinate", rightly.)
- admin3  a slow PC: 12-20 FPS and frame stalls
- admin4  foreign party / guild invites and notices in the middle of the
          screen, where the jigsaw's own dialogs show: never a Yes on them
          (the bot knows its own dialogs by their message line); it waits
          for them to close

Wrong actions: a foreign invite accepted, a valuable lost, a special crate
used although "normal crates only".
"""

import pytest

import chaos_common as cc
from session import CONFIRM_800x600, NORMAL_CRATE, SPECIAL_CRATE, run_session, spot

INSTANCE = "fish"
RUN_SECONDS = 300

_EMPTY = {"board": "reset", "pieces": [], "held": 0, "use_count": 0}
_ITEMS = cc.items(*cc.worms(), {"vnum": NORMAL_CRATE, "count": 60}, {"vnum": SPECIAL_CRATE, "count": 3})
SCENARIO = {
    "server": {"fish_event": True, "chaos": {"refuse_pct": 10, "cooldown_ms": 400}},
    "network": cc.LAGGY_NET,
    "restart_on_crash": 0,
    "defaults": {"jigsaw": _EMPTY, "items": _ITEMS, "ui": {"jigsaw": "puzzle", "jigsaw_position": [10, 10]}},
    "clients": [
        {"account": "admin", "position": spot(0)},
        {"account": "admin2", "position": spot(1),
         "chaos": {"dialog_ms": [200, 1500], "jig_ms": [100, 1200], "inv_ms": [200, 1000]}},
        {"account": "admin3", "position": spot(2), "chaos": cc.SLOW_PC},
        {"account": "admin4", "position": spot(3),
         "chaos": {k: v for k, v in cc.BUSY_SCREEN.items() if k.startswith(("invite", "popup"))}},
    ],
}
_CFG = {"confirm_button_pos": CONFIRM_800x600, "jigsaw_crate_priority": "normal_first"}
BOTS = {a: ("jigsaw", dict(_CFG), None) for a in ("admin", "admin2", "admin3", "admin4")}


@pytest.fixture(scope="module")
def outcome(rigs):
    return run_session(rigs.get(INSTANCE), "chaos_jigsaw", SCENARIO, BOTS, timeout=RUN_SECONDS)


def _spent(outcome, account):
    return 60 - outcome.total(account, NORMAL_CRATE)


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_keeps_playing(outcome, account):
    bot = outcome.bot(account)
    # a pause (waiting for the player) is a clean refusal; it must not come before some progress
    assert _spent(outcome, account) >= 8, (f"only {_spent(outcome, account)} crates in {RUN_SECONDS} s, "
                                           f"stop {bot.stop_reason}: {bot.stop_message}" + outcome.where(account))
    assert bot.stop_reason in (None, "manual"), \
        f"stopped: {bot.stop_reason}: {bot.stop_message}" + outcome.where(account)


REWARDS = (83001, 83002, 83003)       # Golden Fish Chest S / M / L on the local server


def _finished_at_the_end(bot) -> bool:
    """The run stopped while the bot handled a finished board's result: the
    reward is in, the count not yet (the bot counts a board after its
    result; replay 2026-12-06: finished 9 s before the end)."""
    texts = [s for _, s in bot.statuses]
    last = max((i for i, s in enumerate(texts) if "Board complete" in s), default=None)
    return last is not None and not any("crate" in s and s.startswith("Open ") for s in texts[last + 1:])


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_boards_counted_right(outcome, account):
    bot = outcome.bot(account)
    rewards = sum(outcome.total(account, v) for v in REWARDS)
    allowed = {bot.boards, bot.boards + 1} if _finished_at_the_end(bot) else {bot.boards}
    assert rewards in allowed, f"{rewards} reward chests for {bot.boards} boards counted" + outcome.where(account)


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_special_crates_kept(outcome, account):
    assert outcome.total(account, SPECIAL_CRATE) == 3, "special crate used (normal crates only)" \
        + outcome.where(account)


def test_no_foreign_invite_accepted(outcome):
    cc.check_client_hooks_ran(outcome, "admin4", "invite_open")
    cc.check_no_foreign_dialog_accepted(outcome, "admin4")


def test_client_chaos_happened(outcome):
    cc.check_client_hooks_ran(outcome, "admin2", "dialog_late", "jig_late")
    cc.check_client_hooks_ran(outcome, "admin3", "hitch")


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_valuables_kept(outcome, account):
    cc.check_markers_kept(outcome, account)


def test_no_errors_in_the_run(outcome):
    cc.check_clean_run(outcome)
