"""Pregame game-context features for strikeouts: park, home-plate umpire, catcher framing.

WHY THIS EXISTS (experiment 4F, docs/PROJECTIONS.md "Research notes"):
A literature and practitioner review (2026-12-13) found our matchup core matches standard
practice (log5 / odds-ratio, mixture over batters faced). The main inputs that commercial
projections use and we lacked were game context known before first pitch: THE BAT X lists
park, umpire and catcher framing; research ties strike-zone size to strikeout rate (about one
extra K per 100 PA per inch the bottom of the zone drops). This module tests whether those
three add forecast skill on the same folds. Keep them only if paired RPS improves.

All values come from strictly earlier dates (window sums end the day before the game):
- pre_park_k_dev: log-odds of K/PA in games at the home team's park minus log-odds of
  K/PA in that team's road games, trailing PARK_DAYS, each side shrunk to league by
  PRIOR_PA. Comparing to the same team's road games removes the home roster's own K rate.
- pre_umpire_k_dev: log-odds of K/PA in games the plate umpire worked minus league,
  trailing UMPIRE_DAYS, shrunk by PRIOR_PA. Umpires are assigned across all teams, so
  team quality largely averages out. Requires `mlb props officials` to have run; the
  assignment is published on game day, so live use needs a timestamped capture (0B).
- pre_catcher_framing: called strikes above expectation per taken pitch for the catcher
  who caught this pitcher's previous start (personal catchers are common; the actual
  starting catcher is a lineup fact and would not be pregame-legal historically).
  Expectation per location bin comes from earlier seasons only. Trailing FRAMING_DAYS,
  shrunk by PRIOR_TAKES.
"""

import polars as pl

from pipeline.projections.features.matchup import NOT_PA, _logit, window_sums

PARK_DAYS = 1095
UMPIRE_DAYS = 730
FRAMING_DAYS = 365
PRIOR_PA = 3000  # about 40 games of PAs
PRIOR_TAKES = 1500
FEATURES = ["pre_park_k_dev", "pre_umpire_k_dev", "pre_catcher_framing"]


def _frame(result):
    return pl.DataFrame(result.result_rows, schema=list(result.column_names), orient="row", infer_schema_length=None)


def load_context_inputs(client, end):
    params = {"end": end}
    games = _frame(client.query(
        f"""
        SELECT game_pk, any(game_date) AS played_on, any(home_team) AS home_team, any(away_team) AS away_team,
               countIf(NOT ({NOT_PA})) AS pa,
               countIf(event_type IN ('strikeout', 'strikeout_double_play')) AS k
        FROM game_plays WHERE game_date <= {{end:Date}} AND is_complete
        GROUP BY game_pk
        """, parameters=params)).rename({"played_on": "game_date"})
    try:
        umpires = _frame(client.query(
            """SELECT game_pk, argMax(official_id, loaded_at) AS umpire_id FROM game_officials
               WHERE official_type = 'Home Plate' GROUP BY game_pk""", parameters=params))
    except Exception:  # table not created yet: umpire feature stays null
        umpires = pl.DataFrame(schema={"game_pk": pl.Int64, "umpire_id": pl.Int64})
    takes = _frame(client.query(
        """
        SELECT game_pk, game_date, pitcher, fielder_2 AS catcher_id,
               -- location bins of 0.1 in plate-normalized units (x: half plate plus ball ~0.83 ft)
               toInt32(floor(plate_x / 0.83 / 0.1)) AS bx,
               toInt32(floor((plate_z - sz_bot) / (sz_top - sz_bot) / 0.1)) AS bz,
               description = 'called_strike' AS strike
        FROM pitches
        WHERE game_type = 'R' AND game_date <= {end:Date}
          AND description IN ('called_strike', 'ball', 'blocked_ball')
          AND fielder_2 IS NOT NULL AND plate_x IS NOT NULL AND plate_z IS NOT NULL
          AND sz_top > sz_bot
        """, parameters=params))
    return {"games": games, "umpires": umpires, "takes": takes}


def _shrunk_dev(num, den, league, prior):
    return _logit((pl.col(num) + prior * pl.col(league)) / (pl.col(den) + prior)) - _logit(pl.col(league))


def add_context_features(starts, inputs):
    key = ["game_date", "game_pk", "pitcher_id"]
    games = inputs["games"].with_columns(pl.col("game_date").cast(pl.Date))
    targets = starts.select(*key).join(games.select("game_pk", "home_team"), on="game_pk", how="left")

    league = window_sums(games.with_columns(pl.lit(1).alias("_all")), ["_all"], ["pa", "k"],
                         targets.select("game_date").unique().with_columns(pl.lit(1).alias("_all")), PARK_DAYS)
    league = league.select("game_date", (pl.col("k") / pl.col("pa")).alias("lk_park"))

    # Park: home games at the park versus the same team's road games.
    home = window_sums(games.rename({"home_team": "team"}).group_by("game_date", "team").agg(pl.col("pa", "k").sum()),
                       ["team"], ["pa", "k"], targets.select("game_date", pl.col("home_team").alias("team")).unique().drop_nulls(),
                       PARK_DAYS)
    road = window_sums(games.rename({"away_team": "team"}).group_by("game_date", "team").agg(pl.col("pa", "k").sum()),
                       ["team"], ["pa", "k"], targets.select("game_date", pl.col("home_team").alias("team")).unique().drop_nulls(),
                       PARK_DAYS)
    park = (
        home.join(road, on=["game_date", "team"], suffix="_road").join(league, on="game_date")
        .with_columns((_shrunk_dev("k", "pa", "lk_park", PRIOR_PA) - _shrunk_dev("k_road", "pa_road", "lk_park", PRIOR_PA))
                      .alias("pre_park_k_dev"))
        .select("game_date", pl.col("team").alias("home_team"), "pre_park_k_dev")
    )

    # Umpire: K/PA in games he worked behind the plate.
    ump_games = games.join(inputs["umpires"], on="game_pk")
    ump_targets = (
        targets.select("game_date", "game_pk").unique()
        .join(inputs["umpires"], on="game_pk").select("game_date", "game_pk", "umpire_id")
    )
    ump_league = window_sums(games.with_columns(pl.lit(1).alias("_all")), ["_all"], ["pa", "k"],
                             ump_targets.select("game_date").unique().with_columns(pl.lit(1).alias("_all")), UMPIRE_DAYS)
    ump = (
        window_sums(ump_games.group_by("game_date", "umpire_id").agg(pl.col("pa", "k").sum()), ["umpire_id"], ["pa", "k"],
                    ump_targets.select("game_date", "umpire_id").unique(), UMPIRE_DAYS)
        .join(ump_league.select("game_date", (pl.col("k") / pl.col("pa")).alias("lk")), on="game_date")
        .with_columns(_shrunk_dev("k", "pa", "lk", PRIOR_PA).alias("pre_umpire_k_dev"))
        .join(ump_targets, on=["game_date", "umpire_id"])
        .select("game_pk", "pre_umpire_k_dev")
    )

    framing = _framing(starts, inputs["takes"])
    return (
        starts.join(targets.select("game_pk", "pitcher_id", "home_team"), on=["game_pk", "pitcher_id"], how="left")
        .join(park, on=["game_date", "home_team"], how="left")
        .join(ump, on="game_pk", how="left")
        .join(framing, on=key, how="left")
        .drop("home_team")
    )


def _framing(starts, takes):
    """Strikes above expectation per take for the catcher of the pitcher's previous start."""
    key = ["game_date", "game_pk", "pitcher_id"]
    takes = takes.with_columns(pl.col("game_date").cast(pl.Date), pl.col("game_date").dt.year().alias("season"))
    # Expected strike rate per location bin from earlier seasons only (rulebook zone barely moves).
    by_season = takes.group_by("season", "bx", "bz").agg(pl.col("strike").sum().alias("s"), pl.len().alias("n"))
    expected = []
    for season in takes["season"].unique().sort():
        prior = by_season.filter(pl.col("season") < season).group_by("bx", "bz").agg(pl.col("s", "n").sum())
        if prior.height:
            expected.append(prior.select("bx", "bz", (pl.col("s") / pl.col("n")).alias("exp"),
                                         pl.lit(season).alias("season")))
    if not expected:
        return starts.select(key).with_columns(pl.lit(None, dtype=pl.Float64).alias("pre_catcher_framing"))
    scored = (
        takes.join(pl.concat(expected), on=["season", "bx", "bz"])
        .with_columns((pl.col("strike").cast(pl.Float64) - pl.col("exp")).alias("above"))
    )
    daily = scored.group_by("game_date", "catcher_id").agg(pl.col("above").sum(), pl.len().alias("takes"))
    # The catcher of each start: the most frequent fielder_2 on the starter's own pitches.
    caught = (
        takes.group_by("game_pk", "pitcher", "catcher_id").agg(pl.len().alias("n"))
        .sort("n", descending=True).unique(["game_pk", "pitcher"], keep="first")
        .rename({"pitcher": "pitcher_id"})
    )
    history = starts.select(*key).join(caught, on=["game_pk", "pitcher_id"], how="left").drop("n")
    prev = (
        starts.select(*key).sort("game_date")
        .join_asof(history.drop_nulls("catcher_id").select("pitcher_id", pl.col("game_date").alias("d"), "catcher_id").sort("d"),
                   left_on="game_date", right_on="d", by="pitcher_id", strategy="backward",
                   allow_exact_matches=False, check_sortedness=False)
        .drop("d").drop_nulls("catcher_id")
    )
    sums = window_sums(daily, ["catcher_id"], ["above", "takes"],
                       prev.select("game_date", "catcher_id").unique(), FRAMING_DAYS)
    return (
        prev.join(sums, on=["game_date", "catcher_id"])
        .with_columns((pl.col("above") / (pl.col("takes") + PRIOR_TAKES)).alias("pre_catcher_framing"))
        .select(*key, "pre_catcher_framing")
    )
