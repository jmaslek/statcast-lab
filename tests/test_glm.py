import numpy as np
import polars as pl
import pytest

from pipeline.projections.models import glm


def test_fit_recovers_coefficients_with_offset():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(5000, 2))
    offset = rng.normal(-1.2, 0.3, size=5000)
    n = np.full(5000, 24.0)
    p = 1 / (1 + np.exp(-(offset + 0.1 + X @ [0.3, -0.2])))
    k = rng.binomial(24, p).astype(float)
    beta = glm.fit(X, k, n, offset, ridge=0.0)
    assert beta == pytest.approx([0.1, 0.3, -0.2], abs=0.03)


def frame(n, k=6):
    return pl.DataFrame(
        {
            "league_k_rate": [0.22] * n,
            "pitcher_k_rate": [0.25] * n,
            "opponent_k_rate": [0.22] * n,
            "whiff_rate": [None] * n,
            "strikeouts": [k] * n,
            "batters_faced": [24] * n,
        },
        schema_overrides={"whiff_rate": pl.Float64},
    )


def test_small_training_keeps_baseline_rate_and_handles_missing():
    train = glm.design(frame(10))
    rates, beta = glm.fit_rates(train, ["pitcher_dev", "whiff_rate"])
    assert not beta.any()
    assert rates(train)[0] == pytest.approx(0.25, abs=1e-4)  # offset reproduces the matchup rate
    big = glm.design(frame(500))
    rates, beta = glm.fit_rates(big, ["pitcher_dev", "whiff_rate"])
    assert np.isfinite(beta).all() and rates(big)[0] == pytest.approx(0.25, abs=0.01)
