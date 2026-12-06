"""Chaos: the fishing minigame on a strict, busy server (fish instance,
jigsaw event off): 15 % of item use / drop / move refused at random, a
700 ms anti-spam cooldown on them, 8 % of the fishing packets (cast, result)
lost; light lag on top.

- admin   plain fishing (bait use refused now and then)
- admin2  drops every fish: drops refused, too fast, or lost
- admin3  bait on F1-F4 (Paste, Minnow): key changes under refusals
- admin4  2 worms though told 200: the empty key must still end in "bait
          depleted", not in a stop because of refusals, nor a false empty
          key while bait is left
"""

import pytest

import chaos_common as cc
from session import MINNOW, PASTE, WORM, run_session, spot

INSTANCE = "fish"
RUN_SECONDS = 300

SERVER_CHAOS = {"refuse_pct": 15, "cooldown_ms": 700, "fishing_drop_pct": 8}


def bait(vnum, keys):
    return [{"vnum": vnum, "count": 200, "hotkey": k} for k in keys]


SCENARIO = {
    "server": {"fish_event": False, "chaos": SERVER_CHAOS},
    "network": cc.LIGHT_NET,
    "restart_on_crash": 0,
    "defaults": {"items": cc.items(*cc.worms())},
    "clients": [
        {"account": "admin", "position": spot(0)},
        {"account": "admin2", "position": spot(1)},
        {"account": "admin3", "position": spot(2),
         "items": cc.items(*bait(PASTE, ("F1", "F2")), *bait(MINNOW, ("F3", "F4")))},
        {"account": "admin4", "position": spot(3), "items": cc.items({"vnum": WORM, "count": 2, "hotkey": 1})},
    ],
}
BOTS = {
    "admin": ("fishing", {}, None),
    "admin2": ("fishing", cc.drop_config(), None),
    "admin3": ("fishing", {}, {"bait_keys": ["F1", "F2", "F3", "F4"]}),
    "admin4": ("fishing", {}, {"bait_keys": ["1"], "bait": 200}),
}


@pytest.fixture(scope="module")
def outcome(rigs):
    return run_session(rigs.get(INSTANCE), "chaos_fish_server", SCENARIO, BOTS, timeout=RUN_SECONDS,
                       until=lambda r: r["admin4"].stop_reason is not None
                       and all(r[a].games >= 12 for a in ("admin", "admin2", "admin3")))


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3"])
def test_keeps_fishing_through_refusals(outcome, account):
    cc.check_keeps_fishing(outcome, account, min_games=5)


@pytest.mark.parametrize("account", ["admin", "admin2"])
def test_bait_follows_the_games(outcome, account):
    # a refused or lost action may cost a worm without a game; a game without
    # one only with the bait of a lost game left on the rod (check_bait)
    cc.check_bait(outcome, account, 800, slack=3, refused_uses=SERVER_CHAOS["refuse_pct"] / 100)


def test_f_key_bait(outcome):
    # Paste only: a catch can be a Minnow, which adds to the Minnow count
    # (2 of them hid 2 used Paste in the chaos run of 2026-12-04)
    cc.check_bait(outcome, "admin3", 400, vnums=(PASTE,), slack=3, refused_uses=SERVER_CHAOS["refuse_pct"] / 100)
    # Minnow (F3/F4) only after the Paste ran out: a catch adds Minnow, none is taken from them
    assert outcome.total("admin3", MINNOW) >= 400, "Minnow used before the Paste ran out" + outcome.where("admin3")


def test_empty_key_still_ends_in_bait_depleted(outcome):
    bot = outcome.bot("admin4")
    assert bot.stop_reason == "bait_depleted", f"{bot.stop_reason}: {bot.stop_message}" + outcome.where("admin4")
    assert outcome.total("admin4", WORM) == 0, "stopped with bait left" + outcome.where("admin4")


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_valuables_kept(outcome, account):
    cc.check_markers_kept(outcome, account)


def test_no_errors_in_the_run(outcome):
    cc.check_clean_run(outcome)
