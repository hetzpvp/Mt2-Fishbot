"""Chaos: classic fishing on a different, strict server (classic instance):
bites anywhere from 1 s to 50 s (longer than the bot's first bite timeout of
45 s), the best moment to reel moved 0.8 s later than stock, 10 % of the
fishing packets (cast, reel) lost, 10 % of item use / drop refused and a
600 ms anti-spam cooldown; light lag.

- admin   plain
- admin2  drops every fish (drops refused / too fast)
- admin3  bait on F1-F4 (Paste, Minnow)
- admin4  2 worms though told 200: ends in "bait depleted"
"""

import pytest

import chaos_common as cc
from session import MINNOW, PASTE, WORM, run_session, spot

INSTANCE = "classic"
# admin4: with bites up to 50 s the bot waits ~56 s per cast once the worms
# are gone, and each counted miss comes with an uncounted one (the CTRL+G
# toggle back): 2 misses = 4 waits, after up to 2 x 50 s for its two catches
RUN_SECONDS = 420

SERVER_CHAOS = {"bite_min_ms": 1000, "bite_max_ms": 50000, "catch_shift_ms": -800,
                "fishing_drop_pct": 10, "refuse_pct": 10, "cooldown_ms": 600}


def bait(vnum, keys):
    return [{"vnum": vnum, "count": 200, "hotkey": k} for k in keys]


SCENARIO = {
    "server": {"chaos": SERVER_CHAOS},
    "network": cc.LIGHT_NET,
    "restart_on_crash": 0,
    "defaults": {"ui": {"area_map": "closed"}, "items": cc.items(*cc.worms())},
    "clients": [
        {"account": "admin", "position": spot(0)},
        {"account": "admin2", "position": spot(1)},
        {"account": "admin3", "position": spot(2),
         "items": cc.items(*bait(PASTE, ("F1", "F2")), *bait(MINNOW, ("F3", "F4")))},
        {"account": "admin4", "position": spot(3), "items": cc.items({"vnum": WORM, "count": 2, "hotkey": 1})},
    ],
}
_CLASSIC = {"classic_fishing": True}
BOTS = {
    "admin": ("fishing", _CLASSIC, None),
    "admin2": ("fishing", cc.drop_config(**_CLASSIC), None),
    "admin3": ("fishing", _CLASSIC, {"bait_keys": ["F1", "F2", "F3", "F4"]}),
    "admin4": ("fishing", dict(_CLASSIC, classic_miss_limit=2), {"bait_keys": ["1"], "bait": 200}),
}
_maps = {}


def _close_maps(rig):
    for acc in rig.clients:
        _maps[acc] = rig.close_area_map(acc)


@pytest.fixture(scope="module")
def outcome(rigs):
    _maps.clear()
    return run_session(rigs.get(INSTANCE), "chaos_classic_server", SCENARIO, BOTS, timeout=RUN_SECONDS,
                       after_up=_close_maps)


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3"])
def test_keeps_fishing(outcome, account):
    assert _maps.get(account), f"area map could not be closed on {account}"
    cc.check_keeps_fishing(outcome, account, min_games=3)


@pytest.mark.parametrize("account", ["admin", "admin2"])
def test_no_catch_without_a_bite(outcome, account):
    cc.check_bait(outcome, account, 800, slack=3)


def test_f_key_bait(outcome):
    # Paste only: a catch can be a Minnow, which adds to the Minnow count
    # (2 of them hid 2 used Paste in the chaos run of 2026-12-04)
    cc.check_bait(outcome, "admin3", 400, vnums=(PASTE,), slack=3)
    assert outcome.total("admin3", MINNOW) >= 400, "Minnow used before the Paste ran out" + outcome.where("admin3")


def test_empty_key_ends_in_bait_depleted(outcome):
    bot = outcome.bot("admin4")
    assert bot.stop_reason == "bait_depleted", f"{bot.stop_reason}: {bot.stop_message}" + outcome.where("admin4")
    assert outcome.total("admin4", WORM) == 0, "stopped with bait left" + outcome.where("admin4")


@pytest.mark.parametrize("account", ["admin", "admin2", "admin3", "admin4"])
def test_valuables_kept(outcome, account):
    cc.check_markers_kept(outcome, account)


def test_no_errors_in_the_run(outcome):
    cc.check_clean_run(outcome)
