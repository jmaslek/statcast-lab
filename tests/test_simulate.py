import numpy as np
import polars as pl
import pytest

from pipeline.projections.models import simulate as sim

N_HAZARD = 18  # 10 dynamic + 8 static columns


def frame(n=3):
    return pl.DataFrame(
        {
            "mean_pitches": [90.0] * n, "mean_bf": [22.0] * n, "last_pitches": [95.0] * n,
            "rest_days": [4.0] * n, "season_start_number": [8] * n,
            "pitcher_bb_rate": [0.08] * n, "prior_batters_faced": [200] * n,
        }
    )


def fitted(intercept, pools=None):
    beta = np.zeros(N_HAZARD + 1)
    beta[0] = intercept
    return dict(
        beta=beta, mean=np.zeros(N_HAZARD), sd=np.ones(N_HAZARD), league_bb=0.08, league_ppa=3.9,
        pools=pools or {
            "k_outs_recorded": np.array([1]), "k_pitches_thrown": np.array([5]),
            "bb_outs_recorded": np.array([0]), "bb_pitches_thrown": np.array([5]),
            "other_outs_recorded": np.array([1, 0, 2]), "other_pitches_thrown": np.array([3]),
        },
    )


def test_simulation_bounds_determinism_and_removal():
    f = frame()
    d = sim.simulate(f, [0.25] * 3, 75.0, fitted(-3.0), n_draws=500, seed=1)
    k, outs = d["k"], d["outs"]
    d2 = sim.simulate(f, [0.25] * 3, 75.0, fitted(-3.0), n_draws=500, seed=1)
    k2, outs2 = d2["k"], d2["outs"]
    assert (k == k2).all() and (outs == outs2).all()
    assert outs.max() <= 27 and k.min() >= 0
    never_k = sim.simulate(f, [0.0] * 3, None, fitted(-3.0), n_draws=200, seed=2)["k"]
    assert never_k.max() == 0
    d = sim.simulate(f, [0.25] * 3, None, fitted(20.0), n_draws=200, seed=3)
    hook, hook_outs = d["k"], d["outs"]
    assert hook.max() <= 1 and hook_outs.max() <= 2  # removed after the first PA
    pmf = sim.to_pmf(k, 30)
    assert pmf.sum(axis=1) == pytest.approx(np.ones(3)) and (pmf > 0).all()


def test_double_play_cannot_cross_the_inning():
    pools = fitted(-50.0)["pools"] | {"other_outs_recorded": np.array([2]), "k_outs_recorded": np.array([1])}
    outs = sim.simulate(frame(1), [0.0], None, fitted(-50.0, pools), n_draws=50, seed=4)["outs"]
    assert outs.max() == 27  # never removed; every PA is a double play, clipped at each third out


def test_pa_rows_labels_and_inning_runners():
    rows = [  # one start: single, walk, strikeout, double play (inning ends), strikeout (last PA)
        ("single", 0, 0, 1), ("walk", 0, 0, 1), ("strikeout", 1, 1, 1),
        ("grounded_into_double_play", 0, 2, 1), ("strikeout", 1, 1, 1),
    ]
    events = pl.DataFrame(
        {
            "game_pk": [1] * 5, "pitcher_id": [7] * 5, "at_bat_index": list(range(5)), "event": [r[0] for r in rows],
            "strikeouts": [r[1] for r in rows], "outs_recorded": [r[2] for r in rows], "batters_faced": [r[3] for r in rows],
            "pitches_thrown": [4] * 5, "bf_before": [0, 1, 2, 3, 4], "pitches_before": [0, 4, 8, 12, 16],
            "outs_before": [0, 0, 0, 1, 3],
        }
    )
    pa = sim.pa_rows(events).sort("at_bat_index")
    assert pa["kind"].to_list() == ["other", "bb", "k", "other", "k"]
    assert pa["baserunners"].to_list() == [1, 2, 2, 2, 2]
    assert pa["runners_inning"].to_list() == [1, 2, 2, 0, 0]
    assert pa["inning_end"].to_list() == [False, False, False, True, False]
    assert pa["last_pa"].to_list() == [False] * 4 + [True]
    assert sim.hazard_features(
        {c: pa[c].cast(pl.Float64).to_numpy() for c in ("pitches", "bf", "baserunners", "runners_inning", "outs")}
        | {"inning_end": pa["inning_end"].to_numpy()},
        {c: np.full(5, 1.0) for c in sim.STATIC},
    ).shape == (5, N_HAZARD)
