"""Chaos: the fishing minigame (fish instance, jigsaw event off) through a
laggy line (chaos_common.LAGGY_NET: 120 ms round trip + jitter, loss, lag
spikes), one kind of client trouble per character:

- admin   only the lag
- admin2  a slow PC: 12-20 FPS and frame stalls
- admin3  the minigame differs every game: late / missing window, window
          left up after the end, moved window, faster fish, late clicks
- admin4  a busy screen while dropping every fish: foreign party / guild
          invites and notices in the middle (the drop dialog's place), late
          inventory redraws, late dialogs, emotes and chat over the head

Every client also holds valuables it must never lose (chaos_common.MARKERS).
"""

import pytest

import chaos_common as cc
from session import run_session, spot

INSTANCE = "fish"
RUN_SECONDS = 300

SCENARIO = {
    "server": {"fish_event": False},
    "network": cc.LAGGY_NET,
    "restart_on_crash": 0,
    "defaults": {"items": cc.items(*cc.worms())},
    "clients": [
        {"account": "admin", "position": spot(0)},
        {"account": "admin2", "position": spot(1), "chaos": cc.SLOW_PC},
        {"account": "admin3", "position": spot(2), "chaos": cc.MINIGAME_VARIANTS},
        {"account": "admin4", "position": spot(3), "chaos": cc.BUSY_SCREEN},
    ],
}
BOTS = {
    "admin": ("fishing", {}, None),
    "admin2": ("fishing", {}, None),
    "admin3": ("fishing", {}, None),
    "admin4": ("fishing", cc.drop_config(), None),
}


@pytest.fixture(scope="module")
def outcome(rigs):
    return run_session(rigs.get(INSTANCE), "chaos_fish_lag", SCENARIO, BOTS, timeout=RUN_SECONDS,
                       until=lambda r: all(b.games >= 14 for b in r.values()))


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_keeps_fishing(outcome, account):
    cc.check_keeps_fishing(outcome, account, min_games=5)


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3"])
def test_bait_follows_the_games(outcome, account):
    cc.check_bait(outcome, account, 800)


def test_drops_with_a_busy_screen_take_no_foreign_dialog(outcome):
    cc.check_client_hooks_ran(outcome, "admin4", "invite_open", "inv_late")
    cc.check_no_foreign_dialog_accepted(outcome, "admin4")
    cc.check_bait(outcome, "admin4", 800)


def test_client_chaos_happened(outcome):
    cc.check_client_hooks_ran(outcome, "admin2", "hitch")
    cc.check_client_hooks_ran(outcome, "admin3", "fish_open")


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_valuables_kept(outcome, account):
    cc.check_markers_kept(outcome, account)


def test_no_errors_in_the_run(outcome):
    cc.check_clean_run(outcome)
