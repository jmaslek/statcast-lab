from datetime import date

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from pipeline.projections.evaluation.compare import check_holdout, evaluate, pmf_scores
from tests.test_pregame import start


def test_pmf_scores():
    s = pmf_scores([0.25, 0.5, 0.25], 1, 0.5)
    assert s["expected"] == pytest.approx(1)
    assert s["log_score"] == pytest.approx(-0.6931, abs=1e-4)
    assert s["pit"] == pytest.approx(0.5)  # 0.25 + 0.5 * 0.5
    assert s["covered_80"] and s["p_3_plus"] == pytest.approx(0)
    beyond = pmf_scores([1.0], 4, 0.3)
    assert beyond["zero_mass"] and beyond["pit"] == 1 and not beyond["covered_80"]


def test_holdout_guard():
    check_holdout(date(2025, 9, 28))
    with pytest.raises(ValueError, match="holdout"):
        check_holdout(date(2026, 4, 1))
    check_holdout(date(2026, 4, 1), allow=True)


def logs(rows):
    return pl.DataFrame(rows).with_columns(pl.lit("fixture").alias("source_hash"))


def test_identical_starts_and_future_invariance(tmp_path):
    rows = [start(i, i, pitcher=10 + i % 3, k=i % 9) for i in range(1, 28)]
    first = evaluate(logs(rows), date(2025, 4, 5), date(2025, 4, 20), tmp_path / "a")
    counts = first["forecast_by_model"]
    assert first["common_starts"] <= min(counts.values())
    assert {r["n"] for r in first["summary"]} == {first["common_starts"]}
    assert "strikeouts" not in pl.read_parquet(tmp_path / "a" / "forecasts.parquet").columns

    # Mutating games after the window must not change any forecast inside it.
    rows[-1].update(strikeouts=0, batters_faced=3)
    evaluate(logs(rows), date(2025, 4, 5), date(2025, 4, 20), tmp_path / "b")
    read = lambda d: pl.read_parquet(tmp_path / d / "forecasts.parquet")  # noqa: E731
    assert_frame_equal(read("a"), read("b"), check_exact=True)
    with pytest.raises(FileExistsError):
        evaluate(logs(rows), date(2025, 4, 5), date(2025, 4, 20), tmp_path / "a")


def test_beta_binomial_spread():
    from pipeline.projections.evaluation.replay import distribution

    binom = distribution(0.25, {24: 1})
    wide = distribution(0.25, {24: 1}, concentration=20)
    near = distribution(0.25, {24: 1}, concentration=1e7)
    mean = lambda f: sum(k * p for k, p in enumerate(f))  # noqa: E731
    var = lambda f: sum((k - mean(f)) ** 2 * p for k, p in enumerate(f))  # noqa: E731
    assert sum(wide) == pytest.approx(1) and min(wide) >= 0
    assert mean(wide) == pytest.approx(6) and var(wide) > var(binom) * 1.5
    assert near == pytest.approx(binom, abs=1e-6)
    with pytest.raises(ValueError):
        distribution(0.25, {24: 1}, concentration=0)


def test_concentration_fit_detects_overdispersion():
    import random

    from pipeline.projections.evaluation.compare import fit_concentration

    def season(spread, seed):
        rng = random.Random(seed)
        rows = []
        for i in range(400):
            p = min(max(rng.gauss(0.22, spread), 0.01), 0.6)
            k = sum(rng.random() < p for _ in range(24))
            rows.append(start(i, 1 + i // 15, pitcher=i % 20, k=k) | {"batters_faced": 24})
        return logs(rows)

    fold = date(2025, 5, 1)
    wide = fit_concentration(season(0.08, 1), fold)
    tight = fit_concentration(season(0.0, 2), fold)
    assert wide is not None and wide < 100
    # Constant true rates still leave estimation noise in p, so expect a much wider fit, not None.
    assert tight is None or tight > 3 * wide


def test_lineup_models_run_only_with_pregame_columns(tmp_path):
    rows = [start(i, i, pitcher=10 + i % 3, k=i % 9) for i in range(1, 28)]
    plain = evaluate(logs(rows), date(2025, 4, 5), date(2025, 4, 20), tmp_path / "a")
    assert "glm-4b-v1" not in plain["forecast_by_model"]
    assert plain["forecast_by_model"]["glm-4a-v1"] > 0
    assert plain["manifest"]["lineup_mode"] == "none"
    with_lineups = logs(rows).with_columns(
        pl.Series(name, [0.1 * (i % 5) for i in range(27)])
        for name in ("pre_lineup_k_dev", "pre_lineup_whiff_dev", "pre_mix_vulnerability", "pre_matchup_interaction")
    )
    report = evaluate(with_lineups, date(2025, 4, 5), date(2025, 4, 20), tmp_path / "b", lineup_mode="actual")
    assert report["forecast_by_model"]["glm-4b-v1"] > 0
    assert report["retrospective_upper_bound"]


def test_outs_target(tmp_path):
    rows = [start(i, i, pitcher=10 + i % 3, k=i % 9) | {"outs_recorded": 12 + i % 7} for i in range(1, 28)]
    report = evaluate(logs(rows), date(2025, 4, 5), date(2025, 4, 20), tmp_path / "o", target="outs")
    assert report["target"] == "outs" and report["baseline"] == "outs-trailing-empirical-v1"
    names = {s["model"] for s in report["summary"]}
    assert "outs-trailing-empirical-v1" in names and "glm-4b-v1" not in names
    assert {"brier_12_plus", "brier_21_plus"} <= set(report["summary"][0])
    scores = pl.read_parquet(tmp_path / "o" / "scores.parquet")
    assert scores["outs_recorded"].min() >= 12


def test_debut_starts_are_excluded_and_counted(tmp_path):
    rows = [start(i, i, pitcher=10 + i % 3, k=i % 9) for i in range(1, 28)]
    rows.append(start(99, 15, pitcher=77))  # debut inside the window
    report = evaluate(logs(rows), date(2025, 4, 5), date(2025, 4, 20), tmp_path / "d")
    assert report["excluded_no_prior_start"] == 1
    forecasts = pl.read_parquet(tmp_path / "d" / "forecasts.parquet")
    assert 77 not in forecasts["pitcher_id"].to_list()
