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


def test_mixture_weights_prefers_the_better_component():
    from pipeline.projections.evaluation.compare import mixture_weights
    import numpy as np

    rng = np.random.default_rng(0)
    good = rng.uniform(0.2, 0.4, 500)
    bad = rng.uniform(0.0, 0.05, 500)
    w = mixture_weights(np.column_stack([good, bad]))
    assert w.sum() == pytest.approx(1) and w[0] > 0.9
    assert mixture_weights(np.empty((0, 3))).tolist() == pytest.approx([1 / 3] * 3)


def test_blend_uses_only_earlier_folds():
    from pipeline.projections.evaluation.compare import add_blend

    def fc(model, fold, pk, pmf):
        return {"game_date": fold, "game_pk": pk, "pitcher_id": 1, "model": model, "fold": fold, "pmf": pmf}

    april, may = date(2025, 4, 1), date(2025, 5, 1)
    rows = []
    for pk in range(20):  # April: model a always right (outcome 0), model b always wrong
        rows += [fc("a", april, pk, [1.0, 0.0]), fc("b", april, pk, [0.0, 1.0])]
    rows += [fc("a", may, 99, [0.5, 0.5]), fc("b", may, 99, [0.0, 1.0])]
    forecasts = pl.DataFrame(rows)
    labels = pl.DataFrame({"game_date": [april] * 20 + [may], "game_pk": list(range(20)) + [99],
                           "pitcher_id": [1] * 21, "strikeouts": [0] * 20 + [1]})
    out, weights = add_blend(forecasts, labels, ["a", "b", "missing"], "strikeouts")
    assert weights[str(april)] == {"a": 0.5, "b": 0.5}  # first fold: no history
    assert weights[str(may)]["a"] > 0.99  # learned from April only; May's outcome unused
    blended = out.filter((pl.col("model") == "blend-v1") & (pl.col("game_pk") == 99))["pmf"].item().to_list()
    assert blended == pytest.approx([0.5, 0.5], abs=0.01) and sum(blended) == pytest.approx(1)
