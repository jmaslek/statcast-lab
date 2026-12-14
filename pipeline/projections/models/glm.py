"""Binomial regression for the per-BF strikeout rate, fitted inside each fold.

The baseline matchup log odds enter as an offset, so zero coefficients reproduce
the baseline rate. Features are standardized with training-fold statistics only.
"""

import warnings

import numpy as np
import polars as pl

MIN_TRAIN = 200  # below this, keep the baseline rate (all coefficients zero)
RIDGE = 1.0

GROUPS = {
    # Lets each fold reweight the shrunk pitcher and opponent rates instead of fixing both at 1.
    "recal": ["pitcher_dev", "opponent_dev"],
    "pitch": ["whiff_rate", "csw_rate", "four_seam_usage", "four_seam_mph", "pitcher_bb_rate"],
    "context": ["rest_days", "is_home"],
    "swstr": ["swstr_rate"],
    "command": ["zone_rate", "chase_rate", "first_strike_rate"],
    "putaway": ["putaway_rate"],
    "velocity": ["fb_mph", "fb_velo_delta"],
    "arsenal": ["breaking_usage", "offspeed_usage", "ff_ivb", "extension", "release_spread"],
    # 4B, from features.matchup
    "lineup": ["pre_lineup_k_dev"],
    "mix": ["pre_lineup_whiff_dev", "pre_mix_vulnerability"],
    "interaction": ["pre_matchup_interaction"],
    # Early-season K rate runs below the trailing rate; one shift per start, first five.
    "ramp": [f"season_start_{i}" for i in range(5)],
    # 4F/4G experiments from the 2026-12-13 research review (docs/PROJECTIONS.md "Research notes").
    "park": ["pre_park_k_dev"],
    "umpire": ["pre_umpire_k_dev"],
    "framing": ["pre_catcher_framing"],
    "stuff": ["stuff_whiff", "stuff_delta"],
}


def _logit(col):
    col = col.clip(1e-6, 1 - 1e-6)
    return (col / (1 - col)).log()


def design(frame):
    c = pl.col
    league = _logit(c("league_k_rate"))
    return frame.with_columns(
        (_logit(c("pitcher_k_rate")) - league).alias("pitcher_dev"),
        (_logit(c("opponent_k_rate")) - league).alias("opponent_dev"),
        (_logit(c("pitcher_k_rate")) + _logit(c("opponent_k_rate")) - league).alias("offset"),
        *[
            (c("season_start_number") == i).cast(pl.Float64).alias(f"season_start_{i}")
            for i in range(5)
            if "season_start_number" in frame.columns
        ],
    )


def fit(X, k, n, offset, ridge=RIDGE, iters=50):
    """Newton-Raphson for a ridge-penalized binomial GLM with an offset. Column 0 is the intercept."""
    X = np.column_stack([np.ones(len(k)), X])
    beta = np.zeros(X.shape[1])
    for _ in range(iters):
        mu = 1 / (1 + np.exp(-(offset + X @ beta)))
        w = n * mu * (1 - mu)
        hessian = X.T @ (X * w[:, None]) + ridge * np.eye(len(beta))
        step = np.linalg.solve(hessian, X.T @ (k - n * mu) - ridge * beta)
        beta += step
        if np.abs(step).max() < 1e-9:
            break
    return beta


# Rolling-window ratio features as (numerator, denominator) so they can be shrunk to the league.
RATIOS = {
    "whiff_rate": (pl.col("prior_whiffs"), "prior_swings"),
    "csw_rate": (pl.col("prior_whiffs") + pl.col("prior_called"), "prior_tracked"),
    "four_seam_usage": (pl.col("prior_ff_count"), "prior_tracked"),
    "four_seam_mph": (pl.col("prior_ff_speed_sum"), "prior_ff_speed_n"),
    "pitcher_bb_rate": (pl.col("prior_walks"), "prior_batters_faced"),
    "swstr_rate": (pl.col("prior_whiffs"), "prior_tracked"),
    "zone_rate": (pl.col("prior_in_zone"), "prior_tracked"),
    "chase_rate": (pl.col("prior_chases"), "prior_out_zone"),
    "first_strike_rate": (pl.col("prior_first_strikes"), "prior_first_pitches"),
    "putaway_rate": (pl.col("prior_pitch_ks"), "prior_two_strike_pa"),
    "breaking_usage": (pl.col("prior_breaking"), "prior_tracked"),
    "offspeed_usage": (pl.col("prior_offspeed"), "prior_tracked"),
    "fb_mph": (pl.col("prior_fb_speed_sum"), "prior_fb_speed_n"),
    "ff_ivb": (pl.col("prior_ff_ivb_sum"), "prior_ff_ivb_n"),
    "extension": (pl.col("prior_ext_sum"), "prior_ext_n"),
    "stuff_whiff": (pl.col("prior_stuff_sum"), "prior_stuff_n"),
}
PRIOR_WEIGHTS = [0, 50, 100, 200, 400, 800, 1600]  # in denominator units (swings, pitches or BF)


def shrink(frame, prior):
    """Replace ratio features by (num + m * league) / (den + m) for each {feature: (league, m)} with m > 0."""
    return frame.with_columns(
        (
            (RATIOS[f][0].fill_null(0) + m * mu) / (pl.col(RATIOS[f][1]).fill_null(0) + m)
        ).alias(f)
        for f, (mu, m) in prior.items()
        if m > 0
    )


def _fit_fixed(train, columns):
    def matrix(frame):
        return frame.select(pl.col(columns).cast(pl.Float64)).to_numpy()

    X = matrix(train)
    with warnings.catch_warnings():  # all-missing columns are expected early in a season
        warnings.simplefilter("ignore", RuntimeWarning)
        mean = np.nanmean(X, axis=0)
        sd = np.nanstd(X, axis=0)
    sd[~(sd > 0)] = 1.0
    mean = np.nan_to_num(mean)  # an all-missing column contributes nothing

    def standardize(frame):
        return np.nan_to_num((matrix(frame) - mean) / sd)

    k = train["strikeouts"].to_numpy().astype(float)
    n = train["batters_faced"].to_numpy().astype(float)
    offset = train["offset"].to_numpy()
    if train.height >= MIN_TRAIN:
        beta = fit(standardize(train), k, n, offset)
    else:
        beta = np.zeros(len(columns) + 1)

    def eta(frame):
        return frame["offset"].to_numpy() + beta[0] + standardize(frame) @ beta[1:]

    e = eta(train)
    loglik = float(np.sum(k * e - n * np.logaddexp(0, e)))
    return eta, beta, loglik


def fit_rates(train, columns, shrink_ratios=False):
    """Fit on a design frame with labels.

    Returns a function from design frame to rates, the coefficients, and the
    chosen {feature: (league mean, prior weight)}. With shrink_ratios, each ratio
    feature's prior weight is picked by training likelihood, one feature at a time.
    """
    prior = {}
    if shrink_ratios and train.height >= MIN_TRAIN:
        for f in (f for f in columns if f in RATIOS):
            num, den = RATIOS[f]
            mu = train.select(num.sum() / pl.col(den).sum()).item()
            if mu is None or not np.isfinite(mu):
                continue
            best = max(
                PRIOR_WEIGHTS,
                key=lambda m: _fit_fixed(shrink(train, {**prior, f: (mu, m)}), columns)[2],
            )
            prior[f] = (mu, best)
    eta, beta, _ = _fit_fixed(shrink(train, prior), columns)

    def rates(frame):
        return 1 / (1 + np.exp(-eta(shrink(frame, prior))))

    return rates, beta, prior
