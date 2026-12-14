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


def fit_rates(train, columns):
    """Fit on a design frame with labels. Returns a function from design frame to rates, and the coefficients."""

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

    if train.height >= MIN_TRAIN:
        beta = fit(
            standardize(train),
            train["strikeouts"].to_numpy().astype(float),
            train["batters_faced"].to_numpy().astype(float),
            train["offset"].to_numpy(),
        )
    else:
        beta = np.zeros(len(columns) + 1)

    def rates(frame):
        eta = frame["offset"].to_numpy() + beta[0] + standardize(frame) @ beta[1:]
        return 1 / (1 + np.exp(-eta))

    return rates, beta
