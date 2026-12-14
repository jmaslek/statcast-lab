"""Pitch-level "stuff" model: probability of a whiff on a swing from the pitch's physical traits.

WHY THIS EXISTS (experiment 4G, docs/PROJECTIONS.md "Research notes"):
Our pitcher features are rolling outcome rates (whiff, CSW over ten starts), which are noisy
in small samples, early in a season and after arsenal changes. Public "Stuff+" models
(tjStuff+, aStuff+, a whiff-probability XGBoost model) and THE BAT X's pitcher model instead
score every pitch from velocity, movement, spin, extension and release, which stabilizes much
faster than strikeout rate. A FanGraphs piece reports Stuff+ correlating about 0.70 with K%
for qualified starters, but warns it describes pitch quality, not a forecast. So the output
here is only a candidate feature for the strikeout GLM, accepted only if paired RPS improves.

Design:
- Target: whiff (swinging strike, blocked swinging strike, foul tip) given a swing. Location is
  deliberately excluded; this is stuff, not command.
- Features: pitch type (categorical), velocity, spin rate, spin axis, extension, release
  height and side, horizontal and vertical movement, and differences from the pitcher's
  primary fastball in that game (velocity and movement separation). Left-handers are mirrored
  so both hands share one model.
- No leakage: the model scoring season Y is trained only on swings from seasons before Y.
  Each start's pitches are then scored, and per-start sums feed the usual strictly-earlier
  rolling window in features.pregame (columns stuff_sum, stuff_n).
- scikit-learn HistGradientBoostingClassifier (already a dependency); no LightGBM/XGBoost.
"""

import numpy as np
import polars as pl
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss, roc_auc_score

SWINGS = ("swinging_strike", "swinging_strike_blocked", "foul", "foul_tip",
          "hit_into_play", "hit_into_play_no_out", "hit_into_play_score")
WHIFFS = ("swinging_strike", "swinging_strike_blocked", "foul_tip")
PITCH_TYPES = ["FF", "SI", "FC", "SL", "ST", "SV", "CU", "KC", "CS", "CH", "FS", "FO", "SC", "KN"]
FEATURES = ["type_code", "release_speed", "release_spin_rate", "spin_axis", "release_extension",
            "release_pos_x", "release_pos_z", "pfx_x", "pfx_z", "velo_diff", "pfx_x_diff", "pfx_z_diff"]
MAX_TRAIN = 600_000
SEED = 7


def load_pitches(client, season):
    result = client.query(
        """
        SELECT game_pk, game_date, pitcher, p_throws, pitch_type, description,
               release_speed, release_spin_rate, spin_axis, release_extension,
               release_pos_x, release_pos_z, pfx_x, pfx_z
        FROM pitches
        WHERE game_type = 'R' AND toYear(game_date) = {season:UInt16}
          AND description NOT IN ('automatic_ball', 'automatic_strike')
        """,
        parameters={"season": season},
    )
    return pl.DataFrame(result.result_rows, schema=list(result.column_names), orient="row", infer_schema_length=None)


def prepare(pitches):
    """Mirror left-handers, encode pitch type, and add separation from the game's primary fastball."""
    c = pl.col
    lefty = c("p_throws") == "L"
    df = pitches.with_columns(
        pl.when(lefty).then(-c("pfx_x")).otherwise(c("pfx_x")).alias("pfx_x"),
        pl.when(lefty).then(-c("release_pos_x")).otherwise(c("release_pos_x")).alias("release_pos_x"),
        pl.when(lefty).then(360 - c("spin_axis")).otherwise(c("spin_axis")).alias("spin_axis"),
        c("pitch_type").replace_strict({t: i for i, t in enumerate(PITCH_TYPES)}, default=len(PITCH_TYPES),
                                       return_dtype=pl.Int32).alias("type_code"),
        c("description").is_in(SWINGS).alias("swing"),
        c("description").is_in(WHIFFS).alias("whiff"),
    )
    fastballs = (
        df.filter(c("pitch_type").is_in(["FF", "SI", "FC"]))
        .group_by("game_pk", "pitcher", "pitch_type")
        .agg(pl.len().alias("n"), c("release_speed").mean().alias("fb_velo"),
             c("pfx_x").mean().alias("fb_pfx_x"), c("pfx_z").mean().alias("fb_pfx_z"))
        .sort("n", descending=True)
        .unique(["game_pk", "pitcher"], keep="first")
        .drop("pitch_type", "n")
    )
    return df.join(fastballs, on=["game_pk", "pitcher"], how="left").with_columns(
        (c("release_speed") - c("fb_velo")).alias("velo_diff"),
        (c("pfx_x") - c("fb_pfx_x")).alias("pfx_x_diff"),
        (c("pfx_z") - c("fb_pfx_z")).alias("pfx_z_diff"),
    )


def _matrix(df):
    return df.select(pl.col(FEATURES).cast(pl.Float64)).to_numpy()


def fit(train):
    swings = train.filter(pl.col("swing"))
    if swings.height > MAX_TRAIN:
        swings = swings.sample(MAX_TRAIN, seed=SEED)
    model = HistGradientBoostingClassifier(
        max_iter=300, learning_rate=0.08, max_leaf_nodes=63, min_samples_leaf=200,
        categorical_features=[0], early_stopping=True, validation_fraction=0.1, random_state=SEED,
    )
    model.fit(_matrix(swings), swings["whiff"].to_numpy())
    return model


def score_season(model, season_pitches):
    """Per-start sums of predicted whiff-per-swing over all pitches thrown, plus holdout metrics."""
    p = model.predict_proba(_matrix(season_pitches))[:, 1]
    scored = season_pitches.with_columns(pl.Series("stuff", p))
    swings = scored.filter(pl.col("swing"))
    y = swings["whiff"].to_numpy()
    base = swings.group_by("type_code").agg(pl.col("whiff").mean().alias("rate"))
    by_type = swings.join(base, on="type_code")["rate"].to_numpy()  # pitch-type-only benchmark (in-sample rates)
    metrics = {
        "swings": int(len(y)),
        "log_loss": float(log_loss(y, swings["stuff"].to_numpy())),
        "log_loss_pitch_type_only": float(log_loss(y, np.clip(by_type, 1e-6, 1 - 1e-6))),
        "auc": float(roc_auc_score(y, swings["stuff"].to_numpy())),
        "auc_pitch_type_only": float(roc_auc_score(y, by_type)),
    }
    per_start = scored.group_by("game_pk", "pitcher").agg(
        pl.col("stuff").sum().alias("stuff_sum"), pl.col("stuff").count().alias("stuff_n")
    ).rename({"pitcher": "pitcher_id"})
    return per_start, metrics


def build(client, seasons, first_season):
    """Score each season with a model trained on all earlier seasons from first_season."""
    cache = {}

    def get(y):
        if y not in cache:
            cache[y] = prepare(load_pitches(client, y))
        return cache[y]

    outputs, report = [], {}
    for season in seasons:
        train = pl.concat([get(y) for y in range(first_season, season)])
        model = fit(train)
        per_start, metrics = score_season(model, get(season))
        outputs.append(per_start.with_columns(pl.lit(season).alias("season")))
        report[season] = {"trained_on": [first_season, season - 1], **metrics}
    return pl.concat(outputs), report
