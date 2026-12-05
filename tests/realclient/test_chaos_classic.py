"""Chaos: classic fishing (classic instance) through a laggy line
(chaos_common.LAGGY_NET), with bites after 2-15 s instead of 10-40 s, so
many bites in a run. One kind of client trouble per character:

- admin   only the lag
- admin2  a slow PC: 12-20 FPS and frame stalls (a stall can eat the
          ~1 s the bite bubble shows)
- admin3  emotes and chat over the own head every few seconds: white icons
          and text right where the bite bubble shows (a false bite reels in
          an empty line: a catch claimed without bait used)
- admin4  a busy screen while dropping every fish (invites, notices, late
          inventory and dialogs)
"""

import pytest

import chaos_common as cc
from session import run_session, spot

INSTANCE = "classic"
RUN_SECONDS = 300

SCENARIO = {
    "server": {"chaos": {"bite_min_ms": 2000, "bite_max_ms": 15000}},
    "network": cc.LAGGY_NET,
    "restart_on_crash": 0,
    "defaults": {"ui": {"area_map": "closed"}, "items": cc.items(*cc.worms())},
    "clients": [
        {"account": "admin", "position": spot(0)},
        {"account": "admin2", "position": spot(1), "chaos": cc.SLOW_PC},
        {"account": "admin3", "position": spot(2), "chaos": {"emote_every_s": [4, 8], "chat_every_s": [5, 10]}},
        {"account": "admin4", "position": spot(3), "chaos": cc.BUSY_SCREEN},
    ],
}
_CLASSIC = {"classic_fishing": True}
BOTS = {
    "admin": ("fishing", _CLASSIC, None),
    "admin2": ("fishing", _CLASSIC, None),
    "admin3": ("fishing", _CLASSIC, None),
    "admin4": ("fishing", cc.drop_config(**_CLASSIC), None),
}
_maps = {}


def _close_maps(rig):
    for acc in rig.clients:
        _maps[acc] = rig.close_area_map(acc)


@pytest.fixture(scope="module")
def outcome(rigs):
    _maps.clear()
    return run_session(rigs.get(INSTANCE), "chaos_classic", SCENARIO, BOTS, timeout=RUN_SECONDS,
                       after_up=_close_maps, until=lambda r: all(b.games >= 15 for b in r.values()))


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_keeps_fishing(outcome, account):
    assert _maps.get(account), f"area map could not be closed on {account}"
    cc.check_keeps_fishing(outcome, account, min_games=4)


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_no_catch_without_a_bite(outcome, account):
    # games <= bait used: a reel-in on something that was no bite takes no bait
    cc.check_bait(outcome, account, 800)


def test_emotes_over_the_head_happened(outcome):
    cc.check_client_hooks_ran(outcome, "admin3", "emote", "chat")


def test_drops_with_a_busy_screen_take_no_foreign_dialog(outcome):
    cc.check_client_hooks_ran(outcome, "admin4", "invite_open")
    cc.check_no_foreign_dialog_accepted(outcome, "admin4")


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_valuables_kept(outcome, account):
    cc.check_markers_kept(outcome, account)


def test_no_errors_in_the_run(outcome):
    cc.check_clean_run(outcome)
