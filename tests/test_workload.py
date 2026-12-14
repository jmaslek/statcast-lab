import numpy as np
import polars as pl
import pytest

from pipeline.projections.models.workload import bf_weights, fit_bf


def test_fit_bf_learns_pitch_count_and_keeps_short_start_shape():
    rng = np.random.default_rng(1)
    n = 3000
    last = rng.normal(90, 12, n)
    bf = np.rint(0.25 * last + rng.normal(0, 3, n))
    bf[rng.random(n) < 0.05] = 8  # early exits
    train = pl.DataFrame({"last_pitches": last, "rest_days": [None] * n, "batters_faced": bf.astype(int)},
                         schema_overrides={"rest_days": pl.Float64})
    mean, resid, beta = fit_bf(train, ["last_pitches", "rest_days", "not_a_column"])
    hi, lo = mean(pl.DataFrame({"last_pitches": [110.0], "rest_days": [None]}, schema_overrides={"rest_days": pl.Float64}))[0], \
        mean(pl.DataFrame({"last_pitches": [70.0], "rest_days": [None]}, schema_overrides={"rest_days": pl.Float64}))[0]
    assert hi - lo == pytest.approx(0.95 * 0.25 * 40, abs=2)  # attenuated by the early exits
    w = bf_weights(hi, resid(hi))
    assert sum(w.values()) == len(resid(hi)) and min(w) >= 1
    assert sum(c for b, c in w.items() if b <= 15) / sum(w.values()) > 0.03  # early exits survive the shift
    assert len(resid(hi)) < n / 5  # residuals come from the matching predicted-mean decile
