"""Where a held piece lands: servers grip pieces by different cells.

A client takes the cell under the cursor, steps back by the cell the piece is
gripped at, then pushes the piece back inside the board. Our test client
grips like the official one (line of 3 by its middle row, 3-wide pieces by
their middle column); ``ui.jigsaw_grip: "topleft"`` makes it grip every piece
by its top-left cell, as on a player's server (video 2026-12-04: the dark blue
line aimed at rows 0-2 landed on rows 1-3, "does not fit", then discarded).

Each client starts with one piece on the cursor and a board with exactly one
place for it, plus two single free cells (0 and 23) so the board is never
completed and cleared. One crate each: the bot finds the held piece when that
crate does not open, plays it, then plays the crate's piece.

- admin   reference grip, line of 3 into column 4, rows 0-2 (the video's board)
- admin2  top-left grip, the same board: the bug of 2.0.6
- admin3  top-left grip, Z into columns 1-3: gripped by the middle it hits a
          filled cell; the bot places it again with the other grip
- admin4  reference grip, the same Z board: placed at the first try
"""

import pytest

from session import CONFIRM_800x600, NORMAL_CRATE, run_session, spot, worms

INSTANCE = "fish"
RUN_SECONDS = 120

LINE, Z = 1, 6                            # server shape numbers
LINE_CELLS = (4, 10, 16)                  # column 4, rows 0-2
Z_CELLS = (1, 2, 8, 9)                    # columns 1-3, rows 0-1
SPARE = (0, 23)                           # left free: the board is never completed


def _board(hole, held):
    filled = [c for c in range(24) if c not in hole and c not in SPARE]
    return {"board": "reset", "held": held, "use_count": 0,
            "pieces": [{"shape": 2, "cell": c} for c in filled]}


def _client(account, i, grip, hole, held):
    return {"account": account, "position": spot(i),
            "ui": {"jigsaw": "puzzle", "jigsaw_position": [10, 10], "jigsaw_grip": grip},
            "items": worms(200) + [{"vnum": NORMAL_CRATE, "count": 1}],
            "jigsaw": _board(hole, held)}


SCENARIO = {
    "server": {"fish_event": True},
    "restart_on_crash": 0,
    "clients": [
        _client("admin", 0, "reference", LINE_CELLS, LINE),
        _client("admin2", 1, "topleft", LINE_CELLS, LINE),
        _client("admin3", 2, "topleft", Z_CELLS, Z),
        _client("admin4", 3, "reference", Z_CELLS, Z),
    ],
}
_CFG = {"confirm_button_pos": CONFIRM_800x600}
BOTS = {acc: ("jigsaw", dict(_CFG), None) for acc in ("admin", "admin2", "admin3", "admin4")}


@pytest.fixture(scope="module")
def outcome(rigs):
    return run_session(rigs.get(INSTANCE), "jigsaw_grip", SCENARIO, BOTS, timeout=RUN_SECONDS)


def _placed(outcome, account, shape, cell):
    jig = outcome.char(account)["jigsaw"]
    assert jig["held"] == 0, f"piece still held: {jig}" + outcome.where(account)
    assert {"shape": shape, "cell": cell} in jig["pieces"], \
        f"shape {shape} not at cell {cell}: {jig['pieces']}" + outcome.where(account)
    bot = outcome.bot(account)
    assert bot.said("playing it before opening a crate"), outcome.where(account)
    assert not bot.said("did not accept the placement"), "a placement was refused" + outcome.where(account)
    assert not bot.paused, outcome.where(account)


def test_line_in_the_top_rows_on_a_reference_client(outcome):
    _placed(outcome, "admin", LINE, LINE_CELLS[0])


def test_line_in_the_top_rows_when_gripped_by_its_top_cell(outcome):
    _placed(outcome, "admin2", LINE, LINE_CELLS[0])


def test_z_in_a_middle_column_when_gripped_by_its_left_column(outcome):
    _placed(outcome, "admin3", Z, Z_CELLS[0])
    assert outcome.bot("admin3").said("trying the other way"), outcome.where("admin3")


def _first(bot, text):
    return min((t for t, s in bot.statuses if text.lower() in s.lower()), default=None)


def test_z_in_a_middle_column_on_a_reference_client(outcome):
    _placed(outcome, "admin4", Z, Z_CELLS[0])
    # Aim corrections are shared by the windows (one server, one grip). This
    # rig runs both grips on one server: when admin3 has already corrected
    # the 3x2 aim for its grip, admin4 aims that way and needs the other
    # grip once (no piece lost). Without such a correction it places first try.
    a4, a3 = outcome.bot("admin4"), outcome.bot("admin3")
    corrected = _first(a3, "aim corrected")
    placed = _first(a4, "Place jigsaw piece")
    taught_by_other = corrected is not None and placed is not None and corrected < placed
    if not taught_by_other:
        assert not a4.said("trying the other way"), outcome.where("admin4")


def test_no_errors_in_the_run(outcome):
    assert outcome.error is None, outcome.error
    assert not outcome.thread_errors, "\n".join(outcome.thread_errors) + f"\nfiles: {outcome.folder}"
    assert not outcome.logged_errors, "\n".join(outcome.logged_errors) + f"\nfiles: {outcome.folder}"
