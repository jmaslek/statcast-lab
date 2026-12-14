"""Plate-appearance simulation of a start: joint strikeouts, outs, batters faced and pitches.

Each simulated PA is a strikeout (rate from the strikeout model, drawn per outing from a
beta with the fitted concentration), a walk or hit-by-pitch (the pitcher's shrunk rate),
or anything else. Outs and pitches for each PA type are drawn from real starter PAs
before the fold. After each PA a fold-fitted logistic hazard decides whether the manager
removes the starter.

Approximations: no base state. Outs on other PAs come from two empirical pools, split by
whether a double play is possible (a runner reached earlier in the inning and fewer than
two outs), and are clipped at the inning's third out; outs on baserunning plays between PAs (caught
stealing, pickoffs) are added per baserunner at the training rate; baserunners stand in
for runs allowed; the game ends at 27 outs (no walk-off or home-team ninth-inning shortcuts).
"""

import numpy as np
import polars as pl

from pipeline.projections.models import glm

GAME_KEY = ["game_pk", "pitcher_id"]
WALKS = ("walk", "intent_walk", "hit_by_pitch")
MAX_PA = 45
MAX_OUTS = 27
BB_PRIOR_BF = 200
SMOOTH = 0.25  # pseudo-count per support value, so no observed count gets zero mass

# Static inputs per start (from pregame features) and dynamic state after each PA.
STATIC = ["mean_pitches", "last_pitches", "rest_days", *[f"season_start_{i}" for i in range(5)]]


def hazard_features(state, static):
    """Design matrix for the removal hazard. Shared by training and simulation to avoid skew."""
    pitches, bf = state["pitches"], state["bf"]
    excess = pitches - static["mean_pitches"]
    cols = [
        pitches / 100,
        (pitches / 100) ** 2,
        excess / 10,
        np.maximum(excess, 0) ** 2 / 100,
        bf / 10,
        (bf >= 18).astype(float),  # third time through the order
        state["inning_end"].astype(float),
        state["baserunners"] / 5,
        state["runners_inning"] / 2,
        state["outs"] / 10,
        *[static[c] for c in STATIC],
    ]
    return np.column_stack([np.broadcast_to(c, pitches.shape) for c in cols])


def _static_arrays(frame):
    frame = frame.with_columns(
        *[(pl.col("season_start_number") == i).cast(pl.Float64).alias(f"season_start_{i}") for i in range(5)]
    )
    out = {}
    for c in STATIC:
        x = frame[c].cast(pl.Float64).to_numpy()
        out[c] = np.where(np.isnan(x), np.nanmean(x) if np.isfinite(np.nanmean(x)) else 0.0, x)
    return out


def pa_rows(events):
    """Completed starter PAs with the state after each one, in order."""
    e = events.sort("game_pk", "pitcher_id", "at_bat_index").with_columns(
        (pl.col("pitches_before") + pl.col("pitches_thrown")).alias("pitches"),
        (pl.col("bf_before") + pl.col("batters_faced")).alias("bf"),
        (pl.col("outs_before") + pl.col("outs_recorded")).alias("outs"),
    )
    runner_outs = (
        e.filter(pl.col("batters_faced") == 0)
        .group_by(GAME_KEY)
        .agg(pl.col("outs_recorded").sum().alias("start_runner_outs"))
    )
    pa = e.filter(pl.col("batters_faced") == 1).join(runner_outs, on=GAME_KEY, how="left").with_columns(
        pl.col("start_runner_outs").fill_null(0),
        pl.when(pl.col("strikeouts") == 1).then(pl.lit("k"))
        .when(pl.col("event").is_in(WALKS)).then(pl.lit("bb"))
        .otherwise(pl.lit("other")).alias("kind"),
        ((pl.col("outs_recorded") == 0) & (pl.col("strikeouts") == 0)).cast(pl.Int64).alias("on_base"),
        ((pl.col("outs") % 3 == 0) & (pl.col("outs_recorded") > 0)).alias("inning_end"),
        (pl.col("outs_before") // 3).alias("inning_index"),
    )
    return pa.with_columns(
        pl.col("on_base").cum_sum().over(GAME_KEY).alias("baserunners"),
        pl.col("on_base").cum_sum().over(*GAME_KEY, "inning_index").alias("runners_inning"),
        (
            (pl.col("outs_before") % 3 < 2)
            & ((pl.col("on_base").cum_sum().over(*GAME_KEY, "inning_index") - pl.col("on_base")) > 0)
        ).alias("dp_possible"),
        (pl.col("at_bat_index") == pl.col("at_bat_index").max().over(GAME_KEY)).alias("last_pa"),
        pl.col("outs").max().over(GAME_KEY).alias("final_outs"),
    ).with_columns(
        # Inning-ending PAs reset the inning's runner count for the removal decision.
        pl.when(pl.col("inning_end")).then(0).otherwise(pl.col("runners_inning")).alias("runners_inning")
    )


def fit(pa, static_frame):
    """Fit pools and the removal hazard on training PAs joined to their starts' pregame features."""
    rows = pa.join(
        static_frame.select(*GAME_KEY, "mean_pitches", "last_pitches", "rest_days", "season_start_number"),
        on=GAME_KEY,
    )
    rows = rows.filter(pl.col("final_outs") < MAX_OUTS)  # complete games end without a removal
    if rows.height < 1000:
        raise ValueError("Too few training PAs for the simulator")
    static = _static_arrays(rows)
    state = {c: rows[c].cast(pl.Float64).to_numpy() for c in ("pitches", "bf", "baserunners", "runners_inning", "outs")}
    state["inning_end"] = rows["inning_end"].to_numpy()
    X = hazard_features(state, static)
    mean, sd = X.mean(axis=0), X.std(axis=0)
    sd[sd == 0] = 1
    y = rows["last_pa"].cast(pl.Float64).to_numpy()
    beta = glm.fit((X - mean) / sd, y, np.ones_like(y), np.zeros_like(y))

    def pool(kind, col):
        x = pa.filter(pl.col("kind") == kind)[col].to_numpy()
        return x[~np.isnan(x.astype(float))].astype(int)

    pools = {
        f"{kind}_{col}": pool(kind, col)
        for kind in ("k", "bb", "other")
        for col in ("outs_recorded", "pitches_thrown")
    }
    other = pa.filter(pl.col("kind") == "other")
    for flag, name in ((True, "dp"), (False, "nodp")):
        x = other.filter(pl.col("dp_possible") == flag)["outs_recorded"].to_numpy()
        pools[f"other_outs_{name}"] = x if len(x) else pools["other_outs_recorded"]
    league_bb = (pa["kind"] == "bb").mean()
    runner_out_rate = pa.unique(GAME_KEY)["start_runner_outs"].sum() / max(pa["on_base"].sum(), 1)
    league_ppa = pa["pitches_thrown"].mean()
    return dict(beta=beta, mean=mean, sd=sd, pools=pools, league_bb=league_bb, league_ppa=league_ppa,
                runner_out_rate=runner_out_rate)


def simulate(frame, p_k, concentration, fitted, n_draws=4000, seed=0):
    """frame: pregame features for the starts. p_k: per-start K per BF.
    Returns joint draws {k, outs, bf, pitches}, each an (S, N) array."""
    rng = np.random.default_rng(seed)
    S, N = frame.height, n_draws
    static = {c: v[:, None] for c, v in _static_arrays(frame).items()}
    p = np.asarray(p_k, dtype=float)[:, None]
    if concentration:
        p = rng.beta(p * concentration, (1 - p) * concentration, size=(S, N))
    else:
        p = np.broadcast_to(p, (S, N))
    bb_rate = frame["pitcher_bb_rate"].fill_null(fitted["league_bb"]).to_numpy()
    prior_bf = frame["prior_batters_faced"].fill_null(0).to_numpy()
    bb = ((bb_rate * prior_bf + BB_PRIOR_BF * fitted["league_bb"]) / (prior_bf + BB_PRIOR_BF))[:, None]
    ppa = (frame["mean_pitches"] / frame["mean_bf"]).fill_null(fitted["league_ppa"]).fill_nan(fitted["league_ppa"])
    scale = (ppa.to_numpy() / fitted["league_ppa"])[:, None]
    pools = fitted["pools"]

    k = np.zeros((S, N), int)
    outs = np.zeros((S, N), int)
    bf = np.zeros((S, N), int)
    pitches = np.zeros((S, N), float)
    baserunners = np.zeros((S, N), int)
    runners_inning = np.zeros((S, N), int)
    active = np.ones((S, N), bool)
    for _ in range(MAX_PA):
        if not active.any():
            break
        u = rng.random((S, N))
        is_k = u < p
        is_bb = ~is_k & (u < p + bb)
        dp_possible = (outs % 3 < 2) & (runners_inning > 0)
        other_outs = np.where(
            dp_possible,
            rng.choice(pools.get("other_outs_dp", pools["other_outs_recorded"]), (S, N)),
            rng.choice(pools.get("other_outs_nodp", pools["other_outs_recorded"]), (S, N)),
        )
        kind_outs = np.where(
            is_k, rng.choice(pools["k_outs_recorded"], (S, N)), np.where(is_bb, 0, other_outs)
        )
        kind_pitches = np.where(
            is_k, rng.choice(pools["k_pitches_thrown"], (S, N)),
            np.where(is_bb, rng.choice(pools["bb_pitches_thrown"], (S, N)),
                     rng.choice(pools["other_pitches_thrown"], (S, N))),
        )
        on_base = (~is_k) & (kind_outs == 0)
        kind_outs = kind_outs + (on_base & (rng.random((S, N)) < fitted.get("runner_out_rate", 0.0)))
        inning_cap = (outs // 3 + 1) * 3
        new_outs = np.minimum(outs + kind_outs, inning_cap)
        inning_end = (new_outs == inning_cap) & (new_outs > outs)
        # Only active outings change.
        k = np.where(active, k + is_k, k)
        bf = np.where(active, bf + 1, bf)
        pitches = np.where(active, pitches + np.rint(kind_pitches * scale), pitches)
        baserunners = np.where(active, baserunners + on_base, baserunners)
        runners_inning = np.where(active, np.where(inning_end, 0, runners_inning + on_base), runners_inning)
        outs = np.where(active, new_outs, outs)
        state = dict(pitches=pitches, bf=bf.astype(float), baserunners=baserunners.astype(float),
                     runners_inning=runners_inning.astype(float), outs=outs.astype(float), inning_end=inning_end)
        X = hazard_features({c: v.ravel() for c, v in state.items()},
                            {c: np.broadcast_to(v, (S, N)).ravel() for c, v in static.items()})
        eta = fitted["beta"][0] + ((X - fitted["mean"]) / fitted["sd"]) @ fitted["beta"][1:]
        removed = rng.random(S * N) < 1 / (1 + np.exp(-eta))
        active &= ~removed.reshape(S, N) & (outs < MAX_OUTS)
    return dict(k=k, outs=outs, bf=bf, pitches=pitches)


def to_pmf(draws, high):
    """Smoothed histogram over 0..high for each row of draws."""
    counts = np.stack([np.bincount(np.minimum(row, high), minlength=high + 1) for row in draws])
    smoothed = counts + SMOOTH
    return smoothed / smoothed.sum(axis=1, keepdims=True)
