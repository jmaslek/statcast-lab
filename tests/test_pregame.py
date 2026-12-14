from datetime import date, datetime, timedelta, timezone

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from pipeline.projections.features.pregame import build_features, pregame_snapshot


def day(n):
    return date(2025, 4, n)


def start(pk, d, pitcher=10, k=5, hand="R", suspended=False):
    return dict(
        game_pk=pk,
        game_date=day(d),
        pitcher_id=pitcher,
        team_id=1,
        opponent_id=2,
        is_home=1,
        pitch_hand=hand,
        strikeouts=k,
        batters_faced=20,
        outs_recorded=15,
        walks=1,
        pitches_thrown=80,
        suspended=suspended,
    )


def test_prior_days_only_and_cold_start():
    rows = [
        start(1, 1),
        start(2, 5, 11, 10),
        start(3, 5, 12, 1),
        start(4, 7, 13, hand="L"),
    ]
    f = build_features(pl.DataFrame(rows), day(1), day(7))
    first, a, b, left = f.to_dicts()
    assert first["league_k_rate"] is None and first["lineup_source"] == "unavailable"
    assert a["prior_starts"] == 0 and a["history_game_ids"] == []
    assert a["mean_bf"] == 20 and a["mean_pitches"] == 80
    assert a["pitcher_k_rate"] == b["opponent_k_rate"] == 0.25
    assert a["team_bf"] == b["team_bf"] == 20
    assert left["lineup_source"] == "league"
    assert left["opponent_k_rate"] == pytest.approx(16 / 60)
    assert "strikeouts" not in first and "pitches_thrown" not in first


def test_changed_labels_and_future_cannot_change_forecast():
    rows = [start(1, 1), start(2, 5, k=10), start(3, 10, k=1)]
    before = build_features(pl.DataFrame(rows), day(10), day(10))
    after = build_features(
        pl.DataFrame([start(4, 11, k=18), start(3, 10, k=19), *rows[:2]]),
        day(10),
        day(10),
    )
    assert_frame_equal(before, after, check_exact=True)


def test_window_suspension_and_shrinkage():
    rows = [
        start(1, 1),
        start(2, 3, k=20, suspended=True),
        start(3, 6, k=8),
        start(4, 11, k=2),
    ]
    f = build_features(
        pl.DataFrame(rows), day(11), day(11), window=1, prior_bf=20
    ).to_dicts()[0]
    assert f["league_bf"] == 40 and f["team_k"] == 13
    assert f["history_game_ids"] == [3] and f["rest_days"] == 4
    assert f["pitcher_k_rate"] == pytest.approx((8 + 20 * 13 / 40) / 40)
    assert f["mean_k"] == 8 and f["whiff_rate"] is None


def test_incomplete_tracking_only_excluded_from_pitch_metrics():
    rows = [
        dict(
            start(n, n),
            tracked=80 if n != 2 else 79,
            whiffs=4,
            swings=20,
            called=12,
            ff_count=30,
            ff_speed_sum=940.0,
            ff_speed_n=10,
        )
        for n in (1, 2, 3)
    ]
    f = build_features(pl.DataFrame(rows), day(3), day(3)).to_dicts()[0]
    assert f["prior_starts"] == 2 and f["prior_tracked"] == 80
    assert f["csw_rate"] == f["whiff_rate"] == 0.2 and f["four_seam_mph"] == 94


def test_late_scratch_and_lineup_at_cutoff():
    first = datetime(2025, 4, 3, 19, tzinfo=timezone.utc)
    cutoff = first - timedelta(hours=1)
    early = dict(
        observed_at=cutoff,
        pitcher_id=8,
        starter_status="probable",
        lineup=list(range(1, 10)),
    )
    scratch = dict(
        observed_at=cutoff + timedelta(seconds=1),
        pitcher_id=9,
        starter_status="confirmed",
    )
    assert pregame_snapshot(first, [scratch, early]) == pregame_snapshot(first, [early])
    assert pregame_snapshot(first, [scratch])["pitcher_id"] is None
    assert pregame_snapshot(first, [early])["lineup"] == early["lineup"]
    with pytest.raises(ValueError):
        pregame_snapshot(first.replace(tzinfo=None), [])


def test_new_pitch_metrics_and_velocity_delta():
    def row(n, mph):
        return dict(
            start(n, n), tracked=80, whiffs=8, swings=40, called=10, ff_count=40,
            ff_speed_sum=0.0, ff_speed_n=0, in_zone=40, out_zone=40, chases=12,
            first_pitches=20, first_strikes=12, two_strike_pa=10, pitch_ks=5,
            breaking=20, offspeed=8, fb_speed_sum=mph * 10, fb_speed_n=10,
            ff_ivb_sum=160.0, ff_ivb_n=10, ext_sum=520.0, ext_n=80,
            release_ss=80 * 0.01, release_n=80,
        )

    rows = [row(1, 95.0), row(2, 95.0), row(3, 92.0), row(4, 90.0)]
    f = build_features(pl.DataFrame(rows), day(4), day(4)).to_dicts()[0]
    assert f["swstr_rate"] == 0.1 and f["zone_rate"] == 0.5 and f["chase_rate"] == 0.3
    assert f["first_strike_rate"] == 0.6 and f["putaway_rate"] == 0.5
    assert f["breaking_usage"] == 0.25 and f["offspeed_usage"] == 0.1
    assert f["ff_ivb"] == 16 and f["extension"] == 6.5
    assert f["release_spread"] == pytest.approx(0.1)
    assert f["fb_mph"] == pytest.approx(94) and f["fb_velo_delta"] == pytest.approx(-2)  # last 92 vs 94 window
