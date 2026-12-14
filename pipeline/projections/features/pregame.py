"""Starter-only, prior-day features. Never join same-day results to a forecast."""

from datetime import datetime, timedelta, timezone

import polars as pl

VERSION = "starter-v2"
IDENTITY = [
    "game_date",
    "game_pk",
    "pitcher_id",
    "team_id",
    "opponent_id",
    "pitch_hand",
    "is_home",
]
PITCH_METRICS = [
    "tracked",
    "whiffs",
    "swings",
    "called",
    "ff_count",
    "ff_speed_sum",
    "ff_speed_n",
    "in_zone",
    "out_zone",
    "chases",
    "first_pitches",
    "first_strikes",
    "two_strike_pa",
    "pitch_ks",
    "breaking",
    "offspeed",
    "fb_speed_sum",
    "fb_speed_n",
    "ff_ivb_sum",
    "ff_ivb_n",
    "ext_sum",
    "ext_n",
    "release_ss",
    "release_n",
    # From models.stuff (experiment 4G), joined in by `evaluate --stuff`; null when absent.
    "stuff_sum",
    "stuff_n",
]
SWINGS = "('swinging_strike','swinging_strike_blocked','foul','foul_tip','hit_into_play','hit_into_play_no_out','hit_into_play_score')"


def forecastable(features):
    """Starts we forecast: the pitcher has at least one earlier eligible start in the history.
    Debut and no-history starts (call-ups, openers, spot starts) are excluded by policy:
    with no workload history the forecasts were biased high (2024-25: 13.8 outs forecast, 10.8 actual)."""
    return features.filter(pl.col("prior_starts") > 0)


def pregame_snapshot(scheduled_at: datetime, revisions: list[dict]) -> dict:
    """Resolve full-state updates for a single team/game at a known schedule cutoff."""
    if scheduled_at.utcoffset() is None:
        raise ValueError("Scheduled time must include a timezone")
    cutoff = scheduled_at.astimezone(timezone.utc) - timedelta(minutes=60)
    eligible = [r for r in revisions if r["observed_at"] <= cutoff]
    state = max(eligible, key=lambda x: x["observed_at"], default={})
    lineup = state.get("lineup")
    return {
        "as_of": cutoff,
        "pitcher_id": state.get("pitcher_id"),
        "starter_status": state.get("starter_status", "unknown"),
        "lineup": lineup if lineup and len(set(lineup)) == len(lineup) == 9 else None,
    }


def load_history(client, end):
    result = client.query(
        """
        SELECT s.game_date, s.game_pk, s.pitcher_id, s.team_id, s.opponent_id,
               s.pitch_hand, s.is_home, s.suspended, s.strikeouts, s.batters_faced,
               s.pitches_thrown, s.walks, s.outs_recorded, s.source_hash,
               p.* EXCEPT (game_pk, pitcher)
        FROM (SELECT * FROM pitcher_game_logs FINAL WHERE game_date <= {end:Date}) AS s
        LEFT JOIN (
            SELECT game_pk, pitcher, count() AS tracked,
                   countIf(description IN ('swinging_strike','swinging_strike_blocked','foul_tip')) AS whiffs,
                   countIf(description IN """ + SWINGS + """) AS swings,
                   countIf(description = 'called_strike') AS called,
                   countIf(pitch_type = 'FF') AS ff_count,
                   sumIf(toFloat64(release_speed), pitch_type = 'FF' AND isNotNull(release_speed)) AS ff_speed_sum,
                   countIf(pitch_type = 'FF' AND isNotNull(release_speed)) AS ff_speed_n,
                   countIf(zone BETWEEN 1 AND 9) AS in_zone,
                   countIf(zone > 9) AS out_zone,
                   countIf(zone > 9 AND description IN """ + SWINGS + """) AS chases,
                   countIf(pitch_number = 1) AS first_pitches,
                   countIf(pitch_number = 1 AND type IN ('S', 'X')) AS first_strikes,
                   uniqExactIf(at_bat_number, strikes = 2) AS two_strike_pa,
                   countIf(events IN ('strikeout', 'strikeout_double_play')) AS pitch_ks,
                   countIf(pitch_type IN ('SL', 'ST', 'SV', 'CU', 'KC', 'CS')) AS breaking,
                   countIf(pitch_type IN ('CH', 'FS', 'FO', 'SC')) AS offspeed,
                   sumIf(toFloat64(release_speed), pitch_type IN ('FF', 'SI') AND isNotNull(release_speed)) AS fb_speed_sum,
                   countIf(pitch_type IN ('FF', 'SI') AND isNotNull(release_speed)) AS fb_speed_n,
                   sumIf(toFloat64(pfx_z) * 12, pitch_type = 'FF' AND isNotNull(pfx_z)) AS ff_ivb_sum,
                   countIf(pitch_type = 'FF' AND isNotNull(pfx_z)) AS ff_ivb_n,
                   sumIf(toFloat64(release_extension), isNotNull(release_extension)) AS ext_sum,
                   countIf(isNotNull(release_extension)) AS ext_n,
                   -- within-start squared deviation, so pooling across starts ignores rubber moves between starts
                   (varPop(toFloat64(release_pos_x)) + varPop(toFloat64(release_pos_z))) * count(release_pos_x) AS release_ss,
                   count(release_pos_x) AS release_n
            FROM pitches
            WHERE game_type = 'R' AND game_date <= {end:Date}
              AND description NOT IN ('automatic_ball', 'automatic_strike')
            GROUP BY game_pk, pitcher
        ) AS p ON s.game_pk = p.game_pk AND s.pitcher_id = p.pitcher
        SETTINGS join_use_nulls = 1
    """,
        parameters={"end": end},
    )
    if not result.result_rows:
        raise ValueError("No starter logs available through the requested date")
    return pl.DataFrame(
        result.result_rows,
        schema=list(result.column_names),
        orient="row",
        infer_schema_length=None,
    )


def _prior(targets, history, keys, fields, prefix):
    # Sorted by date across all groups. Equal-day matches are intentionally forbidden.
    day = f"{prefix}_last_date"
    right = history.select(*keys, pl.col("game_date").alias(day), *fields)
    return targets.join_asof(
        right,
        left_on="game_date",
        right_on=day,
        by=keys or None,
        strategy="backward",
        allow_exact_matches=False,
        check_sortedness=False,
    )


def _rate(num, den):
    return pl.when(den > 0).then(num / den)


def build_features(logs, start, end, *, window=10, team_window=30, prior_bf=100):
    """Fixed prior weight in BF. Estimate the prior mean from preceding starts only."""
    if start > end or min(window, team_window, prior_bf) <= 0:
        raise ValueError("Invalid date range, window or shrinkage weight")
    logs = logs.sort("game_date", "game_pk", "pitcher_id")
    # Columns prefixed pre_ must be known before the game (e.g. features.matchup); they pass through.
    pregame = [c for c in logs.columns if c.startswith("pre_")]
    targets = logs.filter(pl.col("game_date").is_between(start, end)).select(*IDENTITY, *pregame)
    if targets.is_empty():
        raise ValueError("No starts in the requested range")
    if logs.select("game_pk", "pitcher_id").is_duplicated().any():
        raise ValueError("Duplicate starter labels")
    hist = logs.filter(
        ~pl.col("suspended").cast(pl.Boolean)
        & pl.col("batters_faced").is_not_null()
        & pl.col("pitches_thrown").is_not_null()
    )
    # Missing metric columns (e.g. older fixtures) become null; present ones need complete tracking.
    complete = (
        pl.col("tracked") == pl.col("pitches_thrown") if "tracked" in hist.columns else pl.lit(False)
    )
    hist = hist.with_columns(
        pl.when(complete).then(pl.col(k)).alias(k)
        if k in hist.columns
        else pl.lit(None, dtype=pl.Float64).alias(k)
        for k in PITCH_METRICS
    )

    c = pl.col
    league = (
        hist.group_by("game_date")
        .agg(
            c("strikeouts").sum().alias("league_k"),
            c("batters_faced").sum().alias("league_bf"),
            pl.len().alias("league_starts"),
            c("pitches_thrown").sum().alias("league_pitches"),
        )
        .sort("game_date")
    )
    targets = _prior(
        targets,
        league,
        [],
        [
            c(k).cast(pl.Int64).cum_sum()
            for k in ["league_k", "league_bf", "league_starts", "league_pitches"]
        ],
        "league",
    )

    def roll(name, size, keys):
        return c(name).rolling_sum(size, min_samples=1).over(keys)

    pitcher = ["pitcher_id"]
    team = ["opponent_id", "pitch_hand"]
    targets = _prior(
        targets,
        hist,
        pitcher,
        [
            *[
                roll(k, window, pitcher).alias("prior_" + k)
                for k in [
                    "strikeouts",
                    "batters_faced",
                    "pitches_thrown",
                    "outs_recorded",
                    "walks",
                    *PITCH_METRICS,
                ]
            ],
            roll("fb_speed_sum", 1, pitcher).alias("last_fb_speed_sum"),
            roll("pitches_thrown", 1, pitcher).alias("last_pitches"),
            roll("stuff_sum", 1, pitcher).alias("last_stuff_sum"),
            roll("stuff_n", 1, pitcher).alias("last_stuff_n"),
            roll("batters_faced", 1, pitcher).alias("last_bf"),
            c("game_pk").cum_count().over("pitcher_id", c("game_date").dt.year()).alias("season_starts_through_last"),
            roll("fb_speed_n", 1, pitcher).alias("last_fb_speed_n"),
            c("game_pk")
            .cum_count()
            .over(pitcher)
            .clip(upper_bound=window)
            .alias("prior_starts"),
            pl.concat_list([c("game_pk").shift(i).over(pitcher) for i in range(window)])
            .list.drop_nulls()
            .alias("history_game_ids"),
        ],
        "pitcher",
    )
    targets = _prior(
        targets,
        hist.filter(c("pitch_hand").is_in(["L", "R"])),
        team,
        [
            roll("strikeouts", team_window, team).alias("team_k"),
            roll("batters_faced", team_window, team).alias("team_bf"),
        ],
        "opponent",
    )
    targets = targets.with_columns(
        _rate(c("league_k"), c("league_bf")).alias("league_k_rate"),
        c("prior_starts").fill_null(0),
        c("history_game_ids").fill_null([]),
    )

    def shrink(num, den):
        return (c(num).fill_null(0) + prior_bf * c("league_k_rate")) / (
            c(den).fill_null(0) + prior_bf
        )

    return targets.with_columns(
        shrink("prior_strikeouts", "prior_batters_faced").alias("pitcher_k_rate"),
        shrink("team_k", "team_bf").alias("opponent_k_rate"),
        _rate(c("prior_walks"), c("prior_batters_faced")).alias("pitcher_bb_rate"),
        _rate(c("prior_whiffs"), c("prior_swings")).alias("whiff_rate"),
        _rate(c("prior_whiffs") + c("prior_called"), c("prior_tracked")).alias(
            "csw_rate"
        ),
        _rate(c("prior_ff_count"), c("prior_tracked")).alias("four_seam_usage"),
        _rate(c("prior_ff_speed_sum"), c("prior_ff_speed_n")).alias("four_seam_mph"),
        _rate(c("prior_whiffs"), c("prior_tracked")).alias("swstr_rate"),
        _rate(c("prior_in_zone"), c("prior_tracked")).alias("zone_rate"),
        _rate(c("prior_chases"), c("prior_out_zone")).alias("chase_rate"),
        _rate(c("prior_first_strikes"), c("prior_first_pitches")).alias("first_strike_rate"),
        _rate(c("prior_pitch_ks"), c("prior_two_strike_pa")).alias("putaway_rate"),
        _rate(c("prior_breaking"), c("prior_tracked")).alias("breaking_usage"),
        _rate(c("prior_offspeed"), c("prior_tracked")).alias("offspeed_usage"),
        _rate(c("prior_fb_speed_sum"), c("prior_fb_speed_n")).alias("fb_mph"),
        (
            _rate(c("last_fb_speed_sum"), c("last_fb_speed_n"))
            - _rate(c("prior_fb_speed_sum"), c("prior_fb_speed_n"))
        ).alias("fb_velo_delta"),
        _rate(c("prior_ff_ivb_sum"), c("prior_ff_ivb_n")).alias("ff_ivb"),
        _rate(c("prior_ext_sum"), c("prior_ext_n")).alias("extension"),
        _rate(c("prior_release_ss"), c("prior_release_n")).sqrt().alias("release_spread"),
        _rate(c("prior_stuff_sum"), c("prior_stuff_n")).alias("stuff_whiff"),
        (
            _rate(c("last_stuff_sum"), c("last_stuff_n")) - _rate(c("prior_stuff_sum"), c("prior_stuff_n"))
        ).alias("stuff_delta"),
        _rate(c("prior_strikeouts"), c("prior_starts")).alias("mean_k"),
        _rate(c("prior_batters_faced"), c("prior_starts"))
        .fill_null(_rate(c("league_bf"), c("league_starts")))
        .alias("mean_bf"),
        _rate(c("prior_pitches_thrown"), c("prior_starts"))
        .fill_null(_rate(c("league_pitches"), c("league_starts")))
        .alias("mean_pitches"),
        # Starts earlier this season; 0 when the last eligible start was in a previous season.
        pl.when(c("pitcher_last_date").dt.year() == c("game_date").dt.year())
        .then(c("season_starts_through_last"))
        .otherwise(0)
        .alias("season_start_number"),
        ((c("game_date") - c("pitcher_last_date")).dt.total_days() - 1).alias(
            "rest_days"
        ),
        c("game_date").cast(pl.Datetime("us", "UTC")).alias("as_of"),
        pl.lit("retrospective").alias("forecast_mode"),
        pl.lit("actual_starter").alias("starter_status"),
        pl.when(c("team_bf") > 0)
        .then(pl.lit("team_vs_hand"))
        .when(c("league_bf") > 0)
        .then(pl.lit("league"))
        .otherwise(pl.lit("unavailable"))
        .alias("lineup_source"),
        pl.lit(VERSION).alias("feature_version"),
        pl.lit(window).alias("pitcher_window"),
        pl.lit(team_window).alias("team_window"),
        pl.lit(prior_bf).alias("prior_weight_bf"),
    )
