"""Workload count distributions (batters faced, outs recorded) for a start: a ridge regression
for the mean, fitted inside each fold, plus the training fold's empirical residuals for the
shape, which keeps short starts at their real frequency."""

import warnings
from collections import Counter

import numpy as np
import polars as pl

COLUMNS = [
    "mean_bf",
    "mean_pitches",
    "last_pitches",
    "last_bf",
    "season_start_number",
    "rest_days",
    "prior_starts",
    "pitcher_k_rate",
    "pitcher_bb_rate",
    "is_home",
    "day_of_year",  # starters are shortened late in the season
    # Ramp-up: a separate shift for each of the first five starts of a season.
    *[f"season_start_{i}" for i in range(5)],
]
RESIDUAL_BINS = 10
RIDGE = 1.0
MAX_BF = 40


def fit_bf(train, columns=COLUMNS, ridge=RIDGE, target="batters_faced"):
    """Returns (mean function from frame to array, residual lookup by mean, coefficients).

    The residual lookup returns training residuals from the same predicted-mean decile,
    so long-outing forecasts do not borrow the right tail of short-outing ones.
    """
    train = _with_calendar(train.drop_nulls(target))
    cols = [c for c in columns if c in train.columns]

    def matrix(frame):
        return frame.select(pl.col(cols).cast(pl.Float64)).to_numpy()

    X = matrix(train)
    with warnings.catch_warnings():  # all-missing columns are expected early in a season
        warnings.simplefilter("ignore", RuntimeWarning)
        mean = np.nan_to_num(np.nanmean(X, axis=0))
        sd = np.nanstd(X, axis=0)
    sd[~(sd > 0)] = 1.0

    def design(frame):
        Z = np.nan_to_num((matrix(frame) - mean) / sd)
        return np.column_stack([np.ones(len(Z)), Z])

    y = train[target].to_numpy().astype(float)
    D = design(train)
    penalty = ridge * np.eye(D.shape[1])
    penalty[0, 0] = 0
    beta = np.linalg.solve(D.T @ D + penalty, D.T @ y)

    def predict_mean(frame):
        return design(_with_calendar(frame)) @ beta

    fitted = predict_mean(train)
    residuals = y - fitted
    edges = np.quantile(fitted, np.linspace(0, 1, RESIDUAL_BINS + 1)[1:-1])
    bins = np.digitize(fitted, edges)
    by_bin = [residuals[bins == b] for b in range(RESIDUAL_BINS)]
    by_bin = [r if len(r) else residuals for r in by_bin]

    def residuals_for(mean):
        return by_bin[int(np.digitize(mean, edges))]

    return predict_mean, residuals_for, beta


def _with_calendar(frame):
    if "game_date" in frame.columns and "day_of_year" not in frame.columns:
        frame = frame.with_columns(pl.col("game_date").dt.ordinal_day().alias("day_of_year"))
    if "season_start_number" in frame.columns and "season_start_0" not in frame.columns:
        frame = frame.with_columns(
            (pl.col("season_start_number") == i).cast(pl.Float64).alias(f"season_start_{i}") for i in range(5)
        )
    return frame


def bf_weights(mean, residuals, low=1, high=MAX_BF):
    """Empirical residuals shifted to this start's mean, rounded and clipped to low..high."""
    values = np.clip(np.rint(mean + residuals), low, high).astype(int)
    return Counter(values.tolist())
