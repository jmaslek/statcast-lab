"""Opposing-lineup and pitch-type matchup features for each start, from strictly earlier dates.

Lineups: the first nine distinct batters per team and game by plate appearance order.
`projected` mode uses the opponent's most recent earlier lineup against a starter of
the same hand (pregame-legal). `actual` mode uses the lineup that played: an upper
bound for research, never a forecast.

Batter and pitcher skills use a trailing window of WINDOW_DAYS ending the day before
the start. Pitch groups: fastball (FF, SI, FC), breaking, offspeed.
"""

from datetime import timedelta

import polars as pl

WINDOW_DAYS = 730
GROUPS = {
    "fastball": ("FF", "SI", "FC"),
    "breaking": ("SL", "ST", "SV", "CU", "KC", "CS"),
    "offspeed": ("CH", "FS", "FO", "SC"),
}
# shortcut: fixed priors in PA and swings; fit them inside folds if lineup features earn a place.
PRIOR_PA = 100
PRIOR_SWINGS = 50
# Expected plate appearances against a starter facing about 23 batters, by lineup slot.
SLOT_WEIGHTS = [3, 3, 3, 3, 3, 2, 2, 2, 2]
NOT_PA = "event_type LIKE 'caught_stealing%' OR event_type LIKE 'pickoff%' OR event_type LIKE 'stolen_base%' OR event_type IN ('wild_pitch', 'passed_ball', 'other_out', 'game_advisory')"
SWINGS = "('swinging_strike','swinging_strike_blocked','foul','foul_tip','hit_into_play','hit_into_play_no_out','hit_into_play_score')"
WHIFFS = "('swinging_strike','swinging_strike_blocked','foul_tip')"
FEATURES = [
    "pre_lineup_k_dev",
    "pre_lineup_whiff_dev",
    "pre_mix_vulnerability",
    "pre_matchup_interaction",
]


def _frame(result):
    return pl.DataFrame(result.result_rows, schema=list(result.column_names), orient="row", infer_schema_length=None)


def load_matchup_inputs(client, end):
    grp = "multiIf(" + ", ".join(
        f"pitch_type IN {tuple(types)}, '{g}'" for g, types in GROUPS.items()
    ) + ", 'other')"
    params = {"end": end}
    lineups = _frame(client.query(
        """
        SELECT game_pk, half_inning AS side, batter_id, min(at_bat_index) AS first_pa
        FROM game_plays WHERE game_date <= {end:Date}
        GROUP BY game_pk, side, batter_id
        """, parameters=params))
    batter_k = _frame(client.query(
        f"""
        SELECT game_date, batter_id, pitch_hand,
               countIf(NOT ({NOT_PA})) AS pa,
               countIf(event_type IN ('strikeout', 'strikeout_double_play')) AS k
        FROM game_plays WHERE game_date <= {{end:Date}} AND is_complete
        GROUP BY game_date, batter_id, pitch_hand
        """, parameters=params))
    pitch_side = {}
    for who in ("batter", "pitcher"):
        pitch_side[who] = _frame(client.query(
            f"""
            SELECT game_date, {who} AS {who}_id, {grp} AS grp, count() AS pitches,
                   countIf(description IN {SWINGS}) AS swings,
                   countIf(description IN {WHIFFS}) AS whiffs
            FROM pitches
            WHERE game_type = 'R' AND game_date <= {{end:Date}}
              AND description NOT IN ('automatic_ball', 'automatic_strike')
            GROUP BY game_date, {who}_id, grp
            HAVING grp != 'other'
            """, parameters=params))
    return {"lineups": lineups, "batter_k": batter_k, **pitch_side}


def window_sums(daily, keys, values, targets, days=WINDOW_DAYS):
    """For each target row (game_date + keys), sum values over [date - days, date - 1] per key."""
    cum = (
        daily.sort("game_date")
        .with_columns(pl.col(v).cast(pl.Float64).cum_sum().over(keys) for v in values)
        .select("game_date", *keys, *values)
    )
    out = targets.with_columns((pl.col("game_date") - timedelta(days=days)).alias("_lo"))
    # Cumulative totals through the day before each edge; the difference is the window.
    for edge, suffix in (("game_date", "_hi"), ("_lo", "_lo")):
        right = cum.rename({"game_date": "_d", **{v: v + suffix for v in values}})
        out = (
            out.sort(edge)
            .join_asof(right, left_on=edge, right_on="_d", by=keys, strategy="backward",
                       allow_exact_matches=False, check_sortedness=False)
            .drop("_d")
        )
    return out.with_columns(
        (pl.col(v + "_hi").fill_null(0) - pl.col(v + "_lo").fill_null(0)).alias(v) for v in values
    ).drop("_lo", *[v + s for v in values for s in ("_hi", "_lo")])


def _logit(col):
    col = col.clip(1e-4, 1 - 1e-4)
    return (col / (1 - col)).log()


def _dev(num, den, league, prior):
    """Shrunk log-odds deviation from the league rate."""
    rate = (pl.col(num) + prior * pl.col(league)) / (pl.col(den) + prior)
    return _logit(rate) - _logit(pl.col(league))


def lineups_by_start(starts, lineups, mode):
    """Opponent lineup (list of up to nine batters, in order) for each start."""
    order = (
        lineups.sort("game_pk", "side", "first_pa")
        .group_by("game_pk", "side", maintain_order=True)
        .agg(pl.col("batter_id").head(9).alias("lineup"))
    )
    # The opponent bats in the top half when the starter is at home.
    faced = starts.select(
        "game_date", "game_pk", "pitcher_id", "opponent_id", "pitch_hand",
        pl.when(pl.col("is_home").cast(pl.Boolean)).then(pl.lit("top")).otherwise(pl.lit("bottom")).alias("side"),
    ).join(order, on=["game_pk", "side"], how="left")
    if mode == "actual":
        return faced.select("game_date", "game_pk", "pitcher_id", "pitch_hand", "lineup")
    if mode != "projected":
        raise ValueError("Lineup mode must be projected or actual")
    prior = faced.drop_nulls("lineup").select(
        "opponent_id", "pitch_hand", pl.col("game_date").alias("lineup_date"), "lineup"
    ).sort("lineup_date")
    return (
        faced.drop("lineup").sort("game_date")
        .join_asof(prior, left_on="game_date", right_on="lineup_date", by=["opponent_id", "pitch_hand"],
                   strategy="backward", allow_exact_matches=False, check_sortedness=False)
        .select("game_date", "game_pk", "pitcher_id", "pitch_hand", "lineup")
    )


def add_matchup_features(starts, inputs, mode="projected"):
    """Return starts with pregame `pre_` matchup columns appended (null when no lineup is known)."""
    key = ["game_date", "game_pk", "pitcher_id"]
    lineup = lineups_by_start(starts, inputs["lineups"], mode)
    slots = (
        lineup.drop_nulls("lineup")
        .with_columns(pl.int_ranges(0, pl.col("lineup").list.len()).alias("slot"))
        .explode("lineup", "slot")
        .rename({"lineup": "batter_id"})
        .with_columns(pl.col("slot").replace_strict(dict(enumerate(SLOT_WEIGHTS)), return_dtype=pl.Float64).alias("w"))
    )

    # Batter strikeout rate against the starter's hand.
    bk = window_sums(inputs["batter_k"], ["batter_id", "pitch_hand"], ["pa", "k"],
                     slots.select("game_date", "batter_id", "pitch_hand").unique())
    league_k = window_sums(inputs["batter_k"].group_by("game_date", "pitch_hand").agg(pl.col("pa", "k").sum()),
                           ["pitch_hand"], ["pa", "k"],
                           slots.select("game_date", "pitch_hand").unique())
    bk = bk.join(league_k.select("game_date", "pitch_hand", (pl.col("k") / pl.col("pa")).alias("lk")),
                 on=["game_date", "pitch_hand"])
    bk = bk.with_columns(_dev("k", "pa", "lk", PRIOR_PA).alias("k_dev"))

    # Whiff per swing by pitch group for batters and pitchers, and the league.
    groups = pl.DataFrame({"grp": list(GROUPS)})
    league = window_sums(
        inputs["batter"].group_by("game_date", "grp").agg(pl.col("pitches", "swings", "whiffs").sum()),
        ["grp"], ["pitches", "swings", "whiffs"],
        slots.select("game_date").unique().join(groups, how="cross"),
    ).with_columns(
        (pl.col("whiffs") / pl.col("swings")).alias("lw"),
        (pl.col("pitches") / pl.col("pitches").sum().over("game_date")).alias("league_usage"),
    ).select("game_date", "grp", "lw", "league_usage", pl.col("whiffs").alias("l_wh"), pl.col("swings").alias("l_sw"))

    bw = window_sums(inputs["batter"], ["batter_id", "grp"], ["swings", "whiffs"],
                     slots.select("game_date", "batter_id").unique().join(groups, how="cross"))
    bw = bw.join(league, on=["game_date", "grp"]).with_columns(_dev("whiffs", "swings", "lw", PRIOR_SWINGS).alias("b_dev"))
    b_all = bw.group_by("game_date", "batter_id").agg(
        pl.col("whiffs").sum(), pl.col("swings").sum(),
        (pl.col("l_wh").sum() / pl.col("l_sw").sum()).alias("lw_all"),
    ).with_columns(_dev("whiffs", "swings", "lw_all", PRIOR_SWINGS).alias("b_all_dev"))

    pw = window_sums(inputs["pitcher"], ["pitcher_id", "grp"], ["pitches", "swings", "whiffs"],
                     lineup.select("game_date", "pitcher_id").unique().join(groups, how="cross"))
    pw = pw.join(league, on=["game_date", "grp"]).with_columns(
        _dev("whiffs", "swings", "lw", PRIOR_SWINGS).alias("p_dev"),
        # Usage shrunk toward the league mix by 100 pitches, so new pitchers get a sensible mix.
        ((pl.col("pitches") + 100 * pl.col("league_usage"))
         / (pl.col("pitches").sum().over("game_date", "pitcher_id") + 100)).alias("u"),
    )

    # Center each side on its own level so the interaction carries only relative pitch strengths:
    # the pitcher's best pitch relative to his mix against the batter's worst pitch relative to his.
    p_level = pw.group_by("game_date", "pitcher_id").agg((pl.col("u") * pl.col("p_dev")).sum().alias("p_bar"))
    b_level = bw.group_by("game_date", "batter_id").agg(
        (pl.col("league_usage") * pl.col("b_dev")).sum().alias("b_bar")
    )
    per_batter = (
        slots.join(pw.select("game_date", "pitcher_id", "grp", "u", "p_dev", "league_usage"),
                   on=["game_date", "pitcher_id"])
        .join(bw.select("game_date", "batter_id", "grp", "b_dev"), on=["game_date", "batter_id", "grp"])
        .join(p_level, on=["game_date", "pitcher_id"])
        .join(b_level, on=["game_date", "batter_id"])
        .group_by(*key, "slot", "batter_id", "pitch_hand", "w")
        .agg(
            # Exposure to this pitcher's departure from the league pitch mix.
            ((pl.col("u") - pl.col("league_usage")) * pl.col("b_dev")).sum().alias("mix"),
            (pl.col("u") * (pl.col("p_dev") - pl.col("p_bar")) * (pl.col("b_dev") - pl.col("b_bar")))
            .sum().alias("interaction"),
        )
        .join(b_all.select("game_date", "batter_id", "b_all_dev"), on=["game_date", "batter_id"])
        .join(bk.select("game_date", "batter_id", "pitch_hand", "k_dev"), on=["game_date", "batter_id", "pitch_hand"])
    )

    def wmean(col):
        return (pl.col(col) * pl.col("w")).sum() / pl.col("w").sum()

    feats = per_batter.group_by(key).agg(
        wmean("k_dev").alias("pre_lineup_k_dev"),
        wmean("b_all_dev").alias("pre_lineup_whiff_dev"),
        wmean("mix").alias("pre_mix_vulnerability"),
        wmean("interaction").alias("pre_matchup_interaction"),
        pl.len().alias("pre_lineup_batters"),
    )
    return starts.join(feats, on=key, how="left")
