from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from pipeline.ingest.boxscores import innings_to_outs, parse_starters, store_starts
from pipeline.projections.datasets.starts import workload, reconcile

GAME = {"game_pk": 10, "game_date": date(2025, 4, 1), "shortened": True}


def team(pk):
    pitching = {"gamesStarted": 1, "inningsPitched": "0.0", "strikeOuts": 1, "outs": 0}
    return {
        "team": {"id": pk},
        "players": {
            "starter": {"person": {"id": pk + 100}, "stats": {"pitching": pitching}},
            "bulk": {
                "person": {"id": pk + 200},
                "stats": {"pitching": {"gamesPitched": 1, "outs": 10}},
            },
        },
    }


def test_innings_and_zero_out_start():
    assert innings_to_outs("5.2") == 17
    for invalid in ("5.3", "5.25", "-1.0"):
        with pytest.raises(ValueError):
            innings_to_outs(invalid)
    box = {"teams": {"home": team(1), "away": team(2)}}
    home, away = parse_starters(GAME, box, {(10, 101): "L"})
    assert home["pitch_hand"] == "L" and away["pitch_hand"] is None
    assert home["outs_recorded"] == 0 and home["strikeouts"] == 1
    assert home["pitches_thrown"] is None
    assert home["shortened"] and home["possible_opener"]
    assert home["bulk_candidates"] == [201]
    del box["teams"]["away"]["players"]["starter"]
    with pytest.raises(ValueError, match="expected one starter"):
        parse_starters(GAME, box, {})


def test_refresh_only_writes_changed_side():
    box = {"teams": {"home": team(1), "away": team(2)}}
    records = {}

    class Client:
        def query(self, sql, parameters):
            return SimpleNamespace(
                result_rows=[]
                if "game_plays" in sql
                else [
                    (pk, side, row["source_hash"])
                    for (pk, side), row in records.items()
                ]
            )

        def insert(self, table, rows, column_names):
            for values in rows:
                row = dict(zip(column_names, values, strict=True))
                records[row["game_pk"], row["is_home"]] = row

    client = Client()
    assert store_starts(client, [GAME], lambda _: box) == 2
    assert store_starts(client, [GAME], lambda _: box) == 0
    box["teams"]["home"]["players"]["starter"]["stats"]["pitching"]["strikeOuts"] = 0
    assert store_starts(client, [GAME], lambda _: box) == 1
    assert len(records) == 2 and records[10, 1]["strikeouts"] == 0


def test_runner_outs_and_before_state():
    types = [
        "strikeout",
        "pickoff_1b",
        "strikeout_double_play",
        "intent_walk",
        "catcher_interf",
    ]
    plays = [
        (10, i, 1, "top", 1, 2, event, 0, int(i >= 3)) for i, event in enumerate(types)
    ]
    pitches = {
        (10, 0): [(1, "swinging_strike_blocked", 0, 0)],
        (10, 2): [(1, "called_strike", 0, 0)],
        (10, 3): [(1, "automatic_ball", 0, 0)],
        (10, 4): [(1, "hit_into_play", 0, 0)],
    }
    rows = list(workload(plays, pitches, {(10, 1): 1, (10, 2): 2}))
    assert rows[0]["strikeouts"] == 1 and rows[0]["outs_recorded"] == 0
    assert rows[1]["batters_faced"] == 0
    assert rows[2]["outs_before"] == 1 and rows[2]["strikeouts"] == 1
    assert rows[3]["outs_before"] == 3 and rows[3]["pitches_thrown"] == 0
    assert rows[3]["away_before"] == 0 and rows[4]["away_before"] == 1
    assert rows[4]["bf_before"] == 3 and rows[4]["batters_faced"] == 1


def test_mid_pa_change_and_missing_data():
    plays = [(10, 0, 1, "top", 2, 3, "strikeout", 0, 0)]
    rows = list(
        workload(
            plays,
            {(10, 0): [(1, "ball", 0, 0), (2, "called_strike", 0, 0)]},
            {(10, 0): 1},
        )
    )
    assert rows[0]["pitcher_change"] and rows[0]["pitches_thrown"] == 1
    assert rows[0]["batters_faced"] == rows[0]["strikeouts"] == 0
    assert rows[1]["batters_faced"] == rows[1]["strikeouts"] == 1
    labels = pl.DataFrame(
        [
            dict(
                game_pk=10,
                pitcher_id=1,
                strikeouts=0,
                outs_recorded=0,
                batters_faced=0,
                pitches_thrown=2,
            )
        ]
    )
    assert set(reconcile(labels, pl.DataFrame(rows))["reason"]) == {
        "pitches_thrown_mismatch",
        "mid_pa_change",
    }
    assert reconcile(labels, pl.DataFrame())["reason"].item() == "missing_plays"
    assert next(workload(plays, {}, {}))["missing_tracking"]


@pytest.mark.parametrize("count,charged", [((2, 0), 1), ((3, 1), 1), ((1, 1), 2)])
def test_inherited_walk(count, charged):
    plays = [(10, 0, 1, "top", 2, 3, "walk", 0, 0)]
    pitches = {(10, 0): [(1, "ball", 0, 0), (2, "ball", *count)]}
    rows = list(workload(plays, pitches, {}))
    assert [r["pitcher_id"] for r in rows if r["batters_faced"]] == [charged]


def test_delay_and_steal_do_not_complete_a_pa():
    plays = [
        (10, i, 1, "top", 1, 2, event, 0, 0)
        for i, event in enumerate(["game_advisory", "stolen_base_2b", "intent_walk"])
    ]
    rows = list(workload(plays, {}, {}))
    assert [r["batters_faced"] for r in rows] == [0, 0, 1]
