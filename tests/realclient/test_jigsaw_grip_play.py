"""Whole jigsaw games on clients that grip pieces like other servers do
(see test_jigsaw_grip.py): every crate played, boards finished, a reward per
board, no pause, and the game never refusing a piece more than the grip
learning needs.

- admin   top-left grip (every piece by its top-left cell), 40 normal crates
- admin2  top-left grip, 40 normal crates + 3 special ones first
- admin3  only the 3-wide pieces by their left column ("6:0,0;7:0,0"), 40 crates
- admin4  reference grip, 40 normal crates (the same game as test_jigsaw's admin)
"""

import pytest

from session import CONFIRM_800x600, NORMAL_CRATE, SPECIAL_CRATE, run_session, spot, worms

INSTANCE = "fish"
REWARDS = (83001, 83002, 83003)       # Golden Fish Chest S / M / L on the local server
RUN_SECONDS = 300
MAX_REFUSED = 2                       # placements the game may refuse while a grip is learned

_EMPTY = {"board": "reset", "pieces": [], "held": 0, "use_count": 0}


def _client(account, i, grip, normal, special=0):
    return {"account": account, "position": spot(i),
            "ui": {"jigsaw": "puzzle", "jigsaw_position": [10, 10], "jigsaw_grip": grip},
            "items": worms(200) + [{"vnum": NORMAL_CRATE, "count": normal}]
            + ([{"vnum": SPECIAL_CRATE, "count": special}] if special else [])}


SCENARIO = {
    "server": {"fish_event": True},
    "restart_on_crash": 0,
    "defaults": {"jigsaw": _EMPTY},
    "clients": [
        _client("admin", 0, "topleft", 40),
        _client("admin2", 1, "topleft", 40, 3),
        _client("admin3", 2, "6:0,0;7:0,0", 40),
        _client("admin4", 3, "reference", 40),
    ],
}
_CFG = {"confirm_button_pos": CONFIRM_800x600}
BOTS = {
    "admin": ("jigsaw", dict(_CFG, jigsaw_crate_priority="normal_first"), None),
    "admin2": ("jigsaw", dict(_CFG, jigsaw_crate_priority="special_first"), None),
    "admin3": ("jigsaw", dict(_CFG, jigsaw_crate_priority="normal_first"), None),
    "admin4": ("jigsaw", dict(_CFG, jigsaw_crate_priority="normal_first"), None),
}


@pytest.fixture(scope="module")
def outcome(rigs):
    return run_session(rigs.get(INSTANCE), "jigsaw_grip_play", SCENARIO, BOTS, timeout=RUN_SECONDS)


def _rewards(outcome, account):
    return sum(outcome.total(account, v) for v in REWARDS)


def _played_cleanly(outcome, account, crates):
    bot = outcome.bot(account)
    where = outcome.where(account)
    assert not bot.paused, "paused:\n" + where
    assert not bot.alive_at_end, "still running at the end (out of time?)" + where
    assert bot.said("No jigsaw crates left") or bot.said("No normal jigsaw crates left"), where
    assert outcome.total(account, NORMAL_CRATE) == 0, where
    assert outcome.total(account, SPECIAL_CRATE) == 0, where
    assert bot.crates == crates, f"bot counted {bot.crates} crates for the {crates} the game took" + where
    assert bot.boards >= 1, where
    assert _rewards(outcome, account) == bot.boards, \
        f"{_rewards(outcome, account)} reward chests for {bot.boards} boards" + where
    refused = sum(1 for _, s in bot.statuses if "did not accept the placement" in s)
    assert refused <= MAX_REFUSED, f"{refused} pieces thrown away after a refusal" + where
    assert outcome.char(account)["jigsaw"]["held"] == 0, "a piece was left on the cursor" + where


def test_top_left_grip(outcome):
    _played_cleanly(outcome, "admin", 40)


def test_top_left_grip_with_special_crates_first(outcome):
    _played_cleanly(outcome, "admin2", 43)


def test_three_wide_pieces_gripped_by_their_left_column(outcome):
    _played_cleanly(outcome, "admin3", 40)


def test_reference_grip(outcome):
    _played_cleanly(outcome, "admin4", 40)


def test_no_errors_in_the_run(outcome):
    assert outcome.error is None, outcome.error
    assert not outcome.thread_errors, "\n".join(outcome.thread_errors) + f"\nfiles: {outcome.folder}"
    assert not outcome.logged_errors, "\n".join(outcome.logged_errors) + f"\nfiles: {outcome.folder}"
