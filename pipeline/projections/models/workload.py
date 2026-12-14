"""Batters-faced distribution for a start: a ridge regression for the mean, fitted inside
each fold, plus the training fold's empirical residuals for the shape (keeps short starts)."""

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
]
RIDGE = 1.0
MAX_BF = 40


def fit_bf(train, columns=COLUMNS, ridge=RIDGE):
    """Returns (mean function from frame to array, residuals array)."""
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

    y = train["batters_faced"].to_numpy().astype(float)
    D = design(train)
    penalty = ridge * np.eye(D.shape[1])
    penalty[0, 0] = 0
    beta = np.linalg.solve(D.T @ D + penalty, D.T @ y)

    def predict_mean(frame):
        return design(frame) @ beta

    return predict_mean, y - predict_mean(train), beta


def bf_weights(mean, residuals):
    """Empirical residuals shifted to this start's mean, rounded and clipped to 1..MAX_BF."""
    values = np.clip(np.rint(mean + residuals), 1, MAX_BF).astype(int)
    return Counter(values.tolist())
