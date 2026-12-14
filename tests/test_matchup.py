from datetime import date

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from pipeline.projections.features.matchup import (
    add_matchup_features,
    lineups_by_start,
    window_sums,
)


def day(n):
    return date(2025, 4, n)


def test_window_excludes_same_day_and_old_days():
    daily = pl.DataFrame({"game_date": [day(1), day(3), day(5)], "id": [1, 1, 1], "x": [1, 10, 100]})
    targets = pl.DataFrame({"game_date": [day(1), day(3), day(5), day(6)], "id": [1, 1, 1, 1]})
    out = window_sums(daily, ["id"], ["x"], targets, days=3).sort("game_date")
    # Windows: [Mar 29, Mar 31], [Mar 31, Apr 2], [Apr 2, Apr 4], [Apr 3, Apr 5]
    assert out["x"].to_list() == [0, 1, 10, 110]


STARTS = pl.DataFrame(
    {
        "game_date": [day(2), day(5)],
        "game_pk": [101, 105],
        "pitcher_id": [11, 10],
        "opponent_id": [2, 2],
        "pitch_hand": ["R", "R"],
        "is_home": [0, 1],  # game 101: opponent 2 at home bats bottom; game 105: bats top
    }
)


def lineups(earlier, same_game):
    return pl.DataFrame(
        {
            "game_pk": [101] * 9 + [105] * 9,
            "side": ["bottom"] * 9 + ["top"] * 9,
            "batter_id": earlier + same_game,
            "first_pa": list(range(9)) * 2,
        }
    )


def test_projected_lineup_is_previous_game_against_same_hand():
    data = lineups(list(range(201, 210)), list(range(301, 310)))
    projected = lineups_by_start(STARTS, data, "projected").filter(pl.col("game_pk") == 105)
    actual = lineups_by_start(STARTS, data, "actual").filter(pl.col("game_pk") == 105)
    assert projected["lineup"].item().to_list() == list(range(201, 210))
    assert actual["lineup"].item().to_list() == list(range(301, 310))
    first = lineups_by_start(STARTS, data, "projected").filter(pl.col("game_pk") == 101)
    assert first["lineup"].item() is None  # no earlier game against a righty
    with pytest.raises(ValueError):
        lineups_by_start(STARTS, data, "final")


def inputs(lineup, extra_days=()):
    weak_fb, strong_fb = list(range(201, 210)), list(range(401, 410))
    batter_rows, k_rows = [], []
    for d in (1, *extra_days):
        for b in weak_fb + strong_fb:
            fb_whiffs = 10 if b in weak_fb else 2
            for g, wh in (("fastball", fb_whiffs), ("breaking", 5), ("offspeed", 5)):
                batter_rows.append((day(d), b, g, 30, 20, wh))
            k_rows.append((day(d), b, "R", 4, 2 if b in weak_fb else 1))
    pitcher_rows = [
        (day(1), 10, "fastball", 60, 30, 12),  # strong fastball
        (day(1), 10, "breaking", 20, 10, 2),
        (day(1), 10, "offspeed", 20, 10, 2),
        (day(1), 12, "fastball", 60, 30, 6),
        (day(1), 12, "breaking", 20, 10, 6),
        (day(1), 12, "offspeed", 20, 10, 6),
    ]
    pitch_cols = ["game_date", "id", "grp", "pitches", "swings", "whiffs"]
    return {
        "lineups": lineups(lineup, list(range(301, 310))),
        "batter_k": pl.DataFrame(k_rows, schema=["game_date", "batter_id", "pitch_hand", "pa", "k"], orient="row"),
        "batter": pl.DataFrame(batter_rows, schema=pitch_cols, orient="row").rename({"id": "batter_id"}),
        "pitcher": pl.DataFrame(pitcher_rows, schema=pitch_cols, orient="row").rename({"id": "pitcher_id"}),
    }


def features(lineup, **kw):
    out = add_matchup_features(STARTS, inputs(lineup, **kw), "projected")
    return out.filter(pl.col("game_pk") == 105).to_dicts()[0]


def test_strong_fastball_against_weak_fastball_lineup():
    weak = features(list(range(201, 210)))
    strong = features(list(range(401, 410)))
    assert weak["pre_lineup_batters"] == 9
    assert weak["pre_matchup_interaction"] > 0 > strong["pre_matchup_interaction"]
    assert weak["pre_lineup_k_dev"] > 0 > strong["pre_lineup_k_dev"]
    assert weak["pre_lineup_whiff_dev"] > strong["pre_lineup_whiff_dev"]


def test_same_day_and_future_data_do_not_change_features():
    base = add_matchup_features(STARTS, inputs(list(range(201, 210))), "projected")
    later = add_matchup_features(STARTS, inputs(list(range(201, 210)), extra_days=(5, 9)), "projected")
    assert_frame_equal(base.sort("game_pk"), later.sort("game_pk"))
