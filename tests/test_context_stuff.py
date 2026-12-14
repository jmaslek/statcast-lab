"""Fixtures for experiments 4F (park, umpire, framing) and 4G (pitch-level stuff model)."""

from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest
from polars.testing import assert_frame_equal

from pipeline.projections.features.context import add_context_features
from pipeline.projections.models import stuff


def day(n):
    return date(2025, 4, 1) + timedelta(days=n)


def context_inputs(extra_days=()):
    games, umps, takes = [], [], []
    for d in range(0, 20):
        for gid, home, away, k, ump in ((d * 10 + 1, "HIK", "AAA", 12, 1), (d * 10 + 2, "AAA", "HIK", 6, 2)):
            games.append((gid, day(d), home, away, 38, k))
            umps.append((gid, ump))
            # Catcher 50 frames well (strike on borderline takes), catcher 60 does not.
            for i in range(20):
                takes.append((gid, day(d), 900, 50, 0, 0, i % 2 == 0))
                takes.append((gid, day(d), 901, 60, 0, 0, False))
    for i in range(40):  # a prior season sets the expected strike rate per location bin (25% here)
        takes.append((1, date(2024, 6, 1), 999, 70, 0, 0, i % 4 == 0))
    for d in extra_days:  # same-day and future games must not move earlier features
        games.append((9000 + d, day(d), "HIK", "AAA", 38, 38))
        umps.append((9000 + d, 1))
    return {
        "games": pl.DataFrame(games, schema=["game_pk", "game_date", "home_team", "away_team", "pa", "k"], orient="row"),
        "umpires": pl.DataFrame(umps, schema=["game_pk", "umpire_id"], orient="row"),
        "takes": pl.DataFrame(takes, schema=["game_pk", "game_date", "pitcher", "catcher_id", "bx", "bz", "strike"],
                              orient="row"),
    }


def starts():
    # Pitcher 900 (catcher 50) and 901 (catcher 60) start at "HIK" on day 15; earlier starts give the catcher.
    return pl.DataFrame({
        "game_date": [day(10), day(10), day(15), day(15)],
        "game_pk": [101, 101, 151, 151],
        "pitcher_id": [900, 901, 900, 901],
    })


def test_context_signs():
    out = add_context_features(starts(), context_inputs()).filter(pl.col("game_pk") == 151).sort("pitcher_id")
    assert (out["pre_park_k_dev"] > 0).all()  # more K at HIK's park than in HIK's road games
    assert (out["pre_umpire_k_dev"] > 0).all()  # umpire 1 worked the high-K games
    good, bad = out["pre_catcher_framing"].to_list()
    assert good > bad


def test_context_ignores_same_day_and_future():
    base = add_context_features(starts(), context_inputs())
    later = add_context_features(starts(), context_inputs(extra_days=(15, 19)))
    assert_frame_equal(base.sort("game_pk", "pitcher_id"), later.sort("game_pk", "pitcher_id"))


def test_stuff_mirrors_lefties_and_beats_pitch_type_only():
    rng = np.random.default_rng(0)
    n = 6000
    velo = rng.normal(94, 2.5, n)
    hand = np.where(rng.random(n) < 0.3, "L", "R")
    pitches = pl.DataFrame({
        "game_pk": rng.integers(1, 60, n), "game_date": [date(2024, 5, 1)] * n, "pitcher": rng.integers(1, 30, n),
        "p_throws": hand, "pitch_type": ["FF"] * n,
        "description": np.where(rng.random(n) < 1 / (1 + np.exp(-(velo - 96))), "swinging_strike", "foul"),
        "release_speed": velo, "release_spin_rate": rng.normal(2300, 100, n), "spin_axis": np.full(n, 200.0),
        "release_extension": rng.normal(6.3, 0.3, n), "release_pos_x": np.where(hand == "L", 2.0, -2.0),
        "release_pos_z": rng.normal(5.8, 0.2, n), "pfx_x": np.where(hand == "L", 0.6, -0.6), "pfx_z": rng.normal(1.3, 0.1, n),
    })
    prepared = stuff.prepare(pitches)
    assert prepared.filter(pl.col("p_throws") == "L")["pfx_x"].to_list()[0] == pytest.approx(-0.6)
    assert prepared.filter(pl.col("p_throws") == "L")["spin_axis"].to_list()[0] == pytest.approx(160)
    model = stuff.fit(prepared.head(4000))
    per_start, metrics = stuff.score_season(model, prepared.tail(2000))
    assert metrics["auc"] > metrics["auc_pitch_type_only"] + 0.1
    assert (per_start["stuff_sum"] <= per_start["stuff_n"]).all()
