from datetime import date

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from pipeline.projections.evaluation.replay import distribution, ranked_score, replay
from tests.test_pregame import start


def test_mixture_and_tails():
    pmf = distribution(0.5, {0: 1, 2: 1})
    assert pmf == pytest.approx([0.625, 0.25, 0.125])
    assert ranked_score([1.0], 3) == 3
    assert ranked_score([0, 1.0], 1) == 0
    mass = distribution(0.25, {18: 3, 29: 2})
    assert sum(mass) == pytest.approx(1)
    assert min(mass) >= 0
    tails = [sum(mass[i:]) for i in range(len(mass))]
    assert tails == sorted(tails, reverse=True)


def test_replay_independent_of_target_workload(tmp_path):
    rows = [start(1, 1), start(2, 5), start(3, 10)]
    day = date(2025, 4, 10)

    def run(name):
        data = pl.DataFrame(rows).with_columns(pl.lit("fixture").alias("source_hash"))
        report = replay(data, day, day, tmp_path / name)
        assert report["paired"] == 1
        return pl.read_parquet(tmp_path / name / "predictions.parquet")

    first = run("original")
    rows[-1].update(batters_faced=3, pitches_thrown=21, strikeouts=0)
    rows.append(start(4, 12, k=15))
    assert_frame_equal(first, run("changed"), check_exact=True)
    assert "strikeouts" not in first.columns
    assert first["expected_k"].item() == pytest.approx(5)
    with pytest.raises(FileExistsError):
        run("original")
