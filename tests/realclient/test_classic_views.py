"""Classic fishing with the camera at other distances (classic instance).

The bite bubble is drawn in the world above the character: the farther the
camera, the smaller it is (0.053 of the window height at the login distance,
0.03 at the game's limit) and the lower it sits, until the name tags cover
its lower half. 2.0.6 saw no bite from 1.5x the login distance on.

- admin   1.3x the login distance
- admin2  the game's limit (mouse wheel turned all the way out)
- admin3  0.6x: closer, a larger bubble
- admin4  1.6x
"""

import time

import pytest

from session import WORM, run_session, spot

INSTANCE = "classic"
RUN_SECONDS = 240
ZOOM = {"admin": 1.3, "admin2": "wheel", "admin3": 0.6, "admin4": 1.6}

SCENARIO = {
    "restart_on_crash": 0,
    # the client keeps the area map closed itself (it reopens it after login)
    "defaults": {"ui": {"area_map": "closed"}},
    "clients": [{"account": acc, "position": spot(i)} for i, acc in enumerate(ZOOM)],
}
_CLASSIC = {"classic_fishing": True}
BOTS = {acc: ("fishing", _CLASSIC, None) for acc in ZOOM}
_ready = {}


def _wheel_out(rig, acc):
    """The game's own limit: the wheel turned out until the camera stops."""
    win = rig.clients[acc].window
    rig._xdotool("windowactivate", "--sync", win)
    rig._xdotool("mousemove", "--window", win, 400, 450)
    for _ in range(60):
        rig._xdotool("click", "5")
        time.sleep(0.05)


def _set_views(rig):
    # the camera first: the area map must be closed (and stay closed) after
    # it, or it hides the bubble
    for acc, zoom in ZOOM.items():
        if zoom == "wheel":
            _wheel_out(rig, acc)
        else:
            rig.ui([acc], zoom=zoom)
    time.sleep(1.5)
    rig.ui(list(rig.clients), area_map="closed")
    for acc in rig.clients:
        _ready[acc] = rig.close_area_map(acc)


@pytest.fixture(scope="module")
def outcome(rigs):
    _ready.clear()
    return run_session(rigs.get(INSTANCE), "classic_views", SCENARIO, BOTS, timeout=RUN_SECONDS,
                       after_up=_set_views, until=lambda r: all(b.games >= 5 for b in r.values()))


def _timeouts(bot):
    return sum(1 for _, s in bot.statuses if "Classic fish detection timeout" in s)


def _check(outcome, account):
    bot = outcome.bot(account)
    assert _ready.get(account), f"area map / zoom could not be set on {account}"
    assert bot.stop_reason in (None, "manual"), f"{bot.stop_reason}: {bot.stop_message}" + outcome.where(account)
    assert bot.games >= 2, f"only {bot.games} catches at zoom {ZOOM[account]}" + outcome.where(account)
    used = 800 - outcome.total(account, WORM)
    assert bot.games <= used <= bot.games + _timeouts(bot) + 1, \
        f"{used} bait for {bot.games} catches, {_timeouts(bot)} timeouts" + outcome.where(account)


def test_camera_a_little_farther(outcome):
    _check(outcome, "admin")


def test_camera_at_the_games_limit(outcome):
    _check(outcome, "admin2")


def test_camera_closer(outcome):
    _check(outcome, "admin3")


def test_camera_farther(outcome):
    _check(outcome, "admin4")


def test_no_errors_in_the_run(outcome):
    assert outcome.error is None, outcome.error
    assert not outcome.thread_errors, "\n".join(outcome.thread_errors) + f"\nfiles: {outcome.folder}"
    assert not outcome.logged_errors, "\n".join(outcome.logged_errors) + f"\nfiles: {outcome.folder}"
