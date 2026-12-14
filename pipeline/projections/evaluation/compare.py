"""Walk-forward comparison of strikeout count distributions on identical starts.

Folds are calendar months. A model may fit parameters only on starts dated before
its fold's first day; daily updating from completed prior days is pregame-legal.
"""

import hashlib
import json
import math
import random
import subprocess
from datetime import date, timedelta
from itertools import accumulate
from pathlib import Path

import numpy as np
import polars as pl

from pipeline.projections.evaluation.replay import (
    KEY,
    beta_binomial_log_pmf,
    distribution,
    matchup,
    paired_interval,
    predict,
    ranked_score,
)
from pipeline.projections.features.pregame import VERSION, build_features, forecastable
from pipeline.projections.models import glm, simulate as sim, workload as bf_model

HOLDOUT_START = date(2026, 1, 1)
BASELINE = "beta-binomial-v1"  # accepted in 3C; paired intervals compare against it
THRESHOLDS = range(3, 10)  # P(K >= t), i.e. lines 2.5 through 8.5
LOG_FLOOR = 1e-12


def check_holdout(end, allow=False):
    if end >= HOLDOUT_START and not allow:
        raise ValueError(
            f"{HOLDOUT_START.year} is the untouched holdout. Pass --holdout only for the final frozen evaluation."
        )


def baseline(features, logs, train_end):
    return predict(features, logs).select(*KEY, "pmf")


def trailing_poisson(features, logs, train_end):
    """Poisson around the trailing mean K; the point benchmark as a distribution."""
    rows = []
    for key, m in zip(
        features.select(KEY).iter_rows(), features["mean_k"], strict=True
    ):
        if m is None:
            continue
        pmf = [math.exp(-m) * m**k / math.factorial(k) for k in range(30)]
        pmf[-1] += 1 - sum(pmf)
        rows.append({**dict(zip(KEY, key)), "pmf": pmf})
    return pl.DataFrame(rows, schema={**features.select(KEY).schema, "pmf": pl.List(pl.Float64)})


def oracle_bf(features, logs, train_end):
    """Diagnostic only: baseline K rate with the realized BF. Never a forecast."""
    joined = features.join(logs.select(*KEY, "batters_faced"), on=KEY).drop_nulls(
        ["batters_faced", "league_k_rate"]
    )
    rows = [
        {
            **{k: r[k] for k in KEY},
            "pmf": distribution(
                matchup(r["pitcher_k_rate"], r["opponent_k_rate"], r["league_k_rate"]),
                {r["batters_faced"]: 1},
            ),
        }
        for r in joined.iter_rows(named=True)
    ]
    return pl.DataFrame(rows, schema={**features.select(KEY).schema, "pmf": pl.List(pl.Float64)})


CONCENTRATIONS = [10 * 1.25**i for i in range(32)]  # 10 to about 10,000 BF-equivalents


def training_frame(logs, fold_start):
    """Pregame features and labels for every start before the fold, or None."""
    train = logs.filter(pl.col("game_date") < fold_start)
    if train.is_empty():
        return None
    try:
        # Fit on the same population we forecast.
        feats = forecastable(build_features(train, train["game_date"].min(), fold_start - timedelta(days=1)))
    except ValueError:
        return None
    rows = (
        feats.join(train.select(*KEY, "strikeouts", "batters_faced", "outs_recorded"), on=KEY)
        .drop_nulls(["league_k_rate", "batters_faced", "strikeouts"])
        .filter(pl.col("batters_faced") > 0)
    )
    return rows if rows.height else None


def concentration_mle(data):
    """Best rate concentration for (K, realized BF, rate) triples, or None when binomial fits best.

    BF uncertainty is handled by the mixture at forecast time; this fits only the
    extra spread in the strikeout rate.
    """

    def binomial(k, n, p):
        return math.log(math.comb(n, k)) + k * math.log(p) + (n - k) * math.log1p(-p)

    best, best_ll = None, sum(binomial(k, n, p) for k, n, p in data)
    for c in CONCENTRATIONS:
        ll = sum(beta_binomial_log_pmf(k, n, p, c) for k, n, p in data)
        if ll > best_ll:
            best, best_ll = c, ll
    return best


def fit_concentration(logs, fold_start):
    rows = training_frame(logs, fold_start)
    if rows is None:
        return None
    return concentration_mle(
        [
            (r["strikeouts"], r["batters_faced"], matchup(r["pitcher_k_rate"], r["opponent_k_rate"], r["league_k_rate"]))
            for r in rows.iter_rows(named=True)
        ]
    )


def beta_binomial(features, logs, fold_start):
    c = fit_concentration(logs, fold_start)
    return predict(features, logs, c).select(*KEY, "pmf").with_columns(
        pl.lit(c, dtype=pl.Float64).alias("concentration")
    )


def rate_glm(*groups, shrink_ratios=False, workload=False):
    """Beta-binomial mixture whose rate comes from a fold-fitted binomial GLM over the given feature groups."""
    columns = [col for g in groups for col in glm.GROUPS[g]]

    def fit(features, logs, fold_start):
        """Per-start K-per-BF rates for the fold, plus the fitted pieces. Shared with the simulator."""
        rows = glm.design(features.drop_nulls("league_k_rate"))
        train = training_frame(logs, fold_start)
        c, beta, prior = None, np.zeros(len(columns) + 1), {}
        if train is None:
            rates = lambda f: 1 / (1 + np.exp(-f["offset"].to_numpy()))  # noqa: E731
        else:
            train = glm.design(train)
            rates, beta, prior = glm.fit_rates(train, columns, shrink_ratios)
            # shortcut: concentration uses in-sample rates; fine at thousands of starts per few coefficients.
            c = concentration_mle(
                list(zip(train["strikeouts"], train["batters_faced"], rates(train).tolist()))
            )
        p = dict(zip(rows.select(KEY).iter_rows(), rates(rows).tolist()))
        return dict(rows=rows, train=train, p=p, concentration=c, beta=beta, prior=prior)

    def model(features, logs, fold_start):
        f = fit(features, logs, fold_start)
        rows, train, p, c = f["rows"], f["train"], f["p"], f["concentration"]
        weights = None
        if workload and train is not None:
            mean_bf, residuals, _ = bf_model.fit_bf(train)
            bf = dict(zip(rows.select(KEY).iter_rows(), mean_bf(rows).tolist()))
            weights = lambda r: bf_model.bf_weights(bf[(m := tuple(r[k] for k in KEY))], residuals(bf[m]))  # noqa: E731
        out = predict(
            features, logs, c, rate=lambda r: p[tuple(r[k] for k in KEY)], workload=weights
        ).select(*KEY, "pmf")
        return out.with_columns(
            pl.lit(c, dtype=pl.Float64).alias("concentration"),
            pl.Series("coefficients", [f["beta"].tolist()] * out.height, dtype=pl.List(pl.Float64)),
            pl.lit(json.dumps({g: m for g, (_, m) in f["prior"].items()})).alias("prior_weights"),
        )

    model.columns = ["intercept", *columns]
    model.fit = fit
    return model


GLM_4A = ("recal", "pitch", "context", "putaway", "arsenal")
GLM_K = (*GLM_4A, "lineup", "mix", "ramp")  # current strikeout model's groups
MODELS = {
    "empirical-bf-binomial-v1": baseline,
    "trailing-poisson": trailing_poisson,
    BASELINE: beta_binomial,
    # Ablations (unshrunk recal/pitch/context; each 4A group alone) are recorded in docs/PROJECTIONS.md.
    "glm-shrunk-v1": rate_glm("recal", "pitch", "context", shrink_ratios=True),
    # Frozen 4A set, selected on 2024 and 2025 pooled.
    "glm-4a-v1": rate_glm(*GLM_4A, shrink_ratios=True),
    # Frozen 4B set; needs lineup features, otherwise skipped. Ablations in docs/PROJECTIONS.md.
    "glm-4b-v1": rate_glm(*GLM_4A, "lineup", "mix", shrink_ratios=True),
    # 4D: fitted BF mean with empirical residual shape instead of the pitcher's last ten BF.
    "glm-4b+bf-v3": rate_glm(*GLM_4A, "lineup", "mix", shrink_ratios=True, workload=True),
    "glm-4b+bf+ramp-v1": rate_glm(*GLM_K, shrink_ratios=True, workload=True),
    # 4F context experiments (park, umpire, catcher framing); skipped unless evaluate --context.
    **{
        f"exp-k+{name}-v1": rate_glm(*GLM_K, *groups, shrink_ratios=True, workload=True)
        for name, groups in (("park", ["park"]), ("umpire", ["umpire"]), ("framing", ["framing"]),
                             ("context", ["park", "umpire", "framing"]))
    },
}
DIAGNOSTICS = {"diagnostic-oracle-bf": oracle_bf}

MAX_OUTS = 27
OUTS_PRIOR_STARTS = 3


def _histogram_frame(features, pmfs):
    return pl.DataFrame(
        [{**dict(zip(KEY, k)), "pmf": p} for k, p in pmfs],
        schema={**features.select(KEY).schema, "pmf": pl.List(pl.Float64)},
    )


def outs_trailing(features, logs, fold_start):
    """Outs from the pitcher's last ten eligible starts plus three pseudo-starts at the league
    distribution of earlier days, updated daily. The outs analogue of the original K baseline."""
    history = (
        logs.filter(~pl.col("suspended").cast(pl.Boolean))
        .drop_nulls("outs_recorded")
        .sort("game_date")
        .select("game_date", "outs_recorded")
        .iter_rows()
    )
    by_game = {
        (g, p): o for g, p, o in logs.select("game_pk", "pitcher_id", "outs_recorded").iter_rows()
    }
    league = np.zeros(MAX_OUTS + 1)
    prev = next(history, None)
    pmfs = []
    for row in features.sort(KEY).select(*KEY, "history_game_ids").iter_rows(named=True):
        while prev is not None and prev[0] < row["game_date"]:
            league[min(prev[1], MAX_OUTS)] += 1
            prev = next(history, None)
        if not league.any():
            continue
        counts = np.zeros(MAX_OUTS + 1)
        for g in row["history_game_ids"]:
            o = by_game.get((g, row["pitcher_id"]))
            if o is not None:
                counts[min(o, MAX_OUTS)] += 1
        pmf = (counts + OUTS_PRIOR_STARTS * league / league.sum()) / (counts.sum() + OUTS_PRIOR_STARTS)
        pmfs.append((tuple(row[k] for k in KEY), pmf.tolist()))
    return _histogram_frame(features, pmfs)


def outs_fitted(features, logs, fold_start):
    """Ridge-regression mean outs per fold with the training fold's empirical residuals."""
    train = training_frame(logs, fold_start)
    if train is None or train.drop_nulls("outs_recorded").height < glm.MIN_TRAIN:
        return outs_trailing(features, logs, fold_start)  # same fallback rule as the GLM
    mean, residuals, _ = bf_model.fit_bf(train, target="outs_recorded")
    pmfs = []
    for key, m in zip(features.select(KEY).iter_rows(), mean(features).tolist()):
        w = bf_model.bf_weights(m, residuals(m), low=0, high=MAX_OUTS)
        total = sum(w.values())
        pmfs.append((key, [w.get(i, 0) / total for i in range(MAX_OUTS + 1)]))
    return _histogram_frame(features, pmfs)


OUTS_BASELINE = "outs-trailing-empirical-v1"
OUTS_MODELS = {OUTS_BASELINE: outs_trailing, "outs-fitted-v3": outs_fitted}
SIM_RATE_MODEL = "glm-4b+bf+ramp-v1"


def stuff_models(with_context=False):
    """4G experiment variants; added by evaluate --stuff (stuff columns are not pre_ so cannot self-gate)."""
    models = {"exp-k+stuff-v1": rate_glm(*GLM_K, "stuff", shrink_ratios=True, workload=True)}
    if with_context:
        models["exp-k+context+stuff-v1"] = rate_glm(
            *GLM_K, "park", "umpire", "framing", "stuff", shrink_ratios=True, workload=True
        )
    return models
SIM_CHUNK = 200


def sim_model(events, target, n_draws=2000):
    """Joint PA simulation; returns the strikeout or outs marginal. events: starter PA export."""
    pa = sim.pa_rows(events)

    def model(features, logs, fold_start):
        f = MODELS[SIM_RATE_MODEL].fit(features, logs, fold_start)
        if f["train"] is None:
            raise ValueError("No training starts for the simulator")
        train = f["train"]
        fitted = sim.fit(pa.join(train.select(sim.GAME_KEY), on=sim.GAME_KEY), train)
        rows = f["rows"]
        high = 30 if target == "strikeouts" else MAX_OUTS
        pmfs = []
        for i in range(0, rows.height, SIM_CHUNK):
            chunk = rows.slice(i, SIM_CHUNK)
            p = [f["p"][key] for key in chunk.select(KEY).iter_rows()]
            seed = int(fold_start.strftime("%Y%m%d")) * 1000 + i // SIM_CHUNK
            draws = sim.simulate(chunk, p, f["concentration"], fitted, n_draws, seed)
            pmfs.extend(sim.to_pmf(draws["k" if target == "strikeouts" else "outs"], high).tolist())
        return rows.select(KEY).with_columns(pl.Series("pmf", pmfs, dtype=pl.List(pl.Float64)))

    return model


# 4E: linear pool of component distributions. Components are chosen for diversity: the
# accepted GLM, the best context+stuff candidate (4F/4G), the PA simulation (different workload
# mechanics) and a simple baseline. Missing components (flags not passed) are skipped.
BLEND_COMPONENTS = {
    "strikeouts": ["glm-4b+bf+ramp-v1", "exp-k+context+stuff-v1", "sim-pa-v1", "beta-binomial-v1"],
    "outs": ["outs-fitted-v3", "sim-pa-v1", "outs-trailing-empirical-v1"],
}
BLEND_NAME = "blend-v1"


def mixture_weights(probs, iters=500):
    """EM for linear-pool weights that maximize mean log score.

    probs: (n, m) array, each component's probability of the observed count. Returns weights
    on the simplex; equal weights when there is no training data.
    """
    n, m = probs.shape
    w = np.full(m, 1 / m)
    if n == 0:
        return w
    p = np.maximum(probs, LOG_FLOOR)
    for _ in range(iters):
        r = p * w
        r /= r.sum(axis=1, keepdims=True)
        new = r.mean(axis=0)
        if np.abs(new - w).max() < 1e-9:
            return new
        w = new
    return w


def add_blend(forecasts, labels, components, y):
    """Blend forecasts for each fold with weights fit on earlier folds' forecasts and outcomes only.

    Earlier folds' outcomes are known by each fold's first day, so this is pregame-legal. The
    first fold of a run uses equal weights; start runs a season early to give the blend history.
    Returns (forecasts with blend rows appended, {fold: {component: weight}}).
    """
    present = [m for m in components if m in set(forecasts["model"])]
    if len(present) < 2:
        return forecasts, {}
    wide = None
    for i, m in enumerate(present):
        part = forecasts.filter(pl.col("model") == m).select(*KEY, "fold", pl.col("pmf").alias(f"c{i}"))
        wide = part if wide is None else wide.join(part, on=[*KEY, "fold"])
    wide = wide.join(labels.select(*KEY, y), on=KEY, how="left").sort("fold", *KEY)

    def mass(pmf, k):
        return pmf[k] if k is not None and k < len(pmf) else 0.0

    rows, weights = [], {}
    for fold in wide["fold"].unique().sort():
        train = wide.filter((pl.col("fold") < fold) & pl.col(y).is_not_null())
        probs = np.array([[mass(r[f"c{i}"], r[y]) for i in range(len(present))] for r in train.iter_rows(named=True)])
        w = mixture_weights(probs.reshape(-1, len(present)))
        weights[str(fold)] = dict(zip(present, np.round(w, 4).tolist()))
        for r in wide.filter(pl.col("fold") == fold).iter_rows(named=True):
            size = max(len(r[f"c{i}"]) for i in range(len(present)))
            pmf = np.zeros(size)
            for i in range(len(present)):
                pmf[: len(r[f"c{i}"])] += w[i] * np.asarray(r[f"c{i}"])
            rows.append({**{k: r[k] for k in KEY}, "fold": fold, "pmf": pmf.tolist()})
    blend = pl.DataFrame(rows, schema={**wide.select(*KEY, "fold").schema, "pmf": pl.List(pl.Float64)})
    return pl.concat([forecasts, blend.with_columns(pl.lit(BLEND_NAME).alias("model"))], how="diagonal_relaxed"), weights


TARGETS = {
    "strikeouts": dict(
        column="strikeouts", baseline=BASELINE, thresholds=THRESHOLDS, models=MODELS, diagnostics=DIAGNOSTICS
    ),
    # Thresholds 12 through 21 outs are 4.0 through 7.0 innings (lines 11.5 through 20.5).
    "outs": dict(
        column="outs_recorded", baseline=OUTS_BASELINE, thresholds=range(12, 22), models=OUTS_MODELS, diagnostics={}
    ),
}


def pmf_scores(pmf, k, u, thresholds=THRESHOLDS):
    cdf = list(accumulate(pmf))

    def F(x):
        return 0.0 if x < 0 else (cdf[x] if x < len(cdf) else 1.0)

    mass = pmf[k] if k < len(pmf) else 0.0
    quantile = lambda q: next((i for i, x in enumerate(cdf) if x >= q), len(cdf))  # noqa: E731
    return {
        "expected": sum(i * p for i, p in enumerate(pmf)),
        "ranked_score": ranked_score(pmf, k),
        "log_score": math.log(max(mass, LOG_FLOOR)),
        "zero_mass": mass <= 0,
        "pit": F(k - 1) + u * (F(k) - F(k - 1)),
        "covered_80": quantile(0.1) <= k <= quantile(0.9),
        **{f"p_{t}_plus": 1 - F(t - 1) for t in thresholds},
    }


def _git_revision():
    def run(*args):
        try:
            return subprocess.run(
                ["git", *args], capture_output=True, text=True, check=True
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    return {"commit": run("rev-parse", "HEAD"), "dirty": bool(run("status", "--porcelain"))}


def evaluate(
    logs, start, end, path, *, diagnostics=True, seed=42, allow_holdout=False, lineup_mode="none",
    target="strikeouts", extra_models=None, blend=False,
):
    """lineup_mode records how pre_ matchup columns in logs were built: none, projected or actual.
    target: strikeouts or outs (outs_recorded)."""
    spec = TARGETS[target]
    y, BASELINE, THRESHOLDS = spec["column"], spec["baseline"], spec["thresholds"]
    MODELS, DIAGNOSTICS = {**spec["models"], **(extra_models or {})}, spec["diagnostics"]
    check_holdout(end, allow_holdout)
    logs = logs.filter(pl.col("game_date") <= end).sort(KEY)
    scheduled = build_features(logs, start, end)
    features = forecastable(scheduled)
    if features.is_empty():
        raise ValueError("No forecastable starts: every pitcher in range lacks an earlier start")
    models = {
        name: m
        for name, m in {**MODELS, **(DIAGNOSTICS if diagnostics else {})}.items()
        # Only pre_ inputs can be absent; other GLM columns are derived from the base features.
        if {c for c in getattr(m, "columns", []) if c.startswith("pre_")} <= set(features.columns)
    }

    forecasts = []
    for month in features["game_date"].dt.truncate("1mo").unique().sort():
        fold = features.filter(pl.col("game_date").dt.truncate("1mo") == month)
        for name, model in models.items():
            try:
                out = model(fold, logs, month)
            except ValueError:  # no eligible history in this fold
                continue
            forecasts.append(
                out.with_columns(pl.lit(name).alias("model"), pl.lit(month).alias("fold"))
            )
    if not forecasts:
        raise ValueError("No model produced forecasts for this range")
    forecasts = pl.concat(forecasts, how="diagonal_relaxed")
    blend_weights = {}
    if blend:
        forecasts, blend_weights = add_blend(forecasts, logs, BLEND_COMPONENTS[target], y)
        if blend_weights:
            models = {**models, BLEND_NAME: None}

    attempted = {name: forecasts.filter(pl.col("model") == name).height for name in models}
    common = (
        forecasts.group_by(KEY)
        .agg(pl.col("model").n_unique().alias("n"))
        .filter(pl.col("n") == len(models))
        .select(KEY)
        .sort(KEY)
    )
    rng = random.Random(seed)
    common = common.with_columns(pl.Series("u", [rng.random() for _ in range(common.height)]))
    labelled = (
        forecasts.join(common, on=KEY)
        .join(logs.select(*KEY, y).drop_nulls(y), on=KEY, validate="m:1")
        .join(features.select(*KEY, "prior_starts"), on=KEY)
        .sort("model", *KEY)
    )
    if labelled.is_empty():
        raise ValueError("No start was forecast by every model")
    metrics = pl.DataFrame(
        [pmf_scores(p, k, u, THRESHOLDS) for p, k, u in labelled.select("pmf", y, "u").iter_rows()]
    )
    scored = pl.concat([labelled.drop("pmf", "u", "coefficients", "prior_weights", strict=False), metrics], how="horizontal").with_columns(
        (pl.col("expected") - pl.col(y)).abs().alias("absolute_error"),
        pl.col("game_date").dt.year().alias("season"),
        pl.col("prior_starts")
        .cut([0, 4, 9], labels=["0", "1-4", "5-9", "10 (full window)"])
        .cast(pl.String)
        .alias("experience"),
        pl.col("fold").dt.strftime("%Y-%m").alias("month"),
    )

    c = pl.col
    brier = [
        (c(f"p_{t}_plus") - (c(y) >= t).cast(pl.Float64)).pow(2).mean().alias(f"brier_{t}_plus")
        for t in THRESHOLDS
    ]
    summary_aggs = [
        pl.len().alias("n"),
        c("absolute_error").mean().alias("mae"),
        c("ranked_score").mean(),
        c("log_score").mean(),
        c("zero_mass").sum().alias("zero_mass_count"),
        c("covered_80").mean().alias("coverage_80"),
        *brier,
    ]
    summary = scored.group_by("model").agg(summary_aggs).sort("ranked_score")
    segments = pl.concat(
        [
            scored.group_by("model", c(seg).alias("value"))
            .agg(summary_aggs[:4])
            .with_columns(pl.lit(seg).alias("segment"))
            for seg in ("season", "month", "experience")
        ],
        how="vertical_relaxed",
    ).sort("segment", "value", "model")
    pit = (
        scored.group_by("model", (c("pit") * 10).floor().clip(0, 9).cast(pl.Int8).alias("bin"))
        .agg(pl.len().alias("n"))
        .sort("model", "bin")
    )
    reliability = pl.concat(
        [
            scored.group_by(
                "model", (c(f"p_{t}_plus") * 10).floor().clip(0, 9).cast(pl.Int8).alias("decile")
            )
            .agg(
                pl.len().alias("n"),
                c(f"p_{t}_plus").mean().alias("forecast"),
                (c(y) >= t).mean().alias("observed"),
            )
            .with_columns(pl.lit(t).alias("threshold"))
            for t in THRESHOLDS
        ]
    ).sort("model", "threshold", "decile")

    base = scored.filter(c("model") == BASELINE).select(*KEY, "ranked_score", "log_score")
    paired = {}
    for name in models:
        if name == BASELINE:
            continue
        both = scored.filter(c("model") == name).join(base, on=KEY, suffix="_base")
        paired[name] = {
            "ranked_score_minus_baseline_95pct": paired_interval(
                both, seed, "ranked_score", "ranked_score_base"
            ),
            "log_score_minus_baseline_95pct": paired_interval(
                both, seed, "log_score", "log_score_base"
            ),
        }

    path.mkdir(parents=True, exist_ok=False)
    logs.write_parquet(path / "inputs.parquet")
    forecasts.write_parquet(path / "forecasts.parquet")  # no observed results
    scored.write_parquet(path / "scores.parquet")
    for name, frame in [("segments", segments), ("pit", pit), ("reliability", reliability)]:
        frame.write_csv(path / f"{name}.csv")
    report = {
        "manifest": {
            "revision": _git_revision(),
            "source_sha256": hashlib.sha256(
                b"".join(
                    p.read_bytes()
                    for p in sorted(Path(__file__).parents[1].rglob("*.py"))
                )
            ).hexdigest(),
            "inputs_sha256": hashlib.sha256((path / "inputs.parquet").read_bytes()).hexdigest(),
            "label_hash": hashlib.sha256("".join(sorted(logs["source_hash"])).encode()).hexdigest(),
            "feature_version": VERSION,
            "mode": "retrospective",
            "history_start": str(logs["game_date"].min()),
            "start": str(start),
            "end": str(end),
            "folds": "calendar months; fitted parameters use starts before the fold, daily updates use prior days",
            "seed": seed,
            "holdout_start": str(HOLDOUT_START),
            "holdout_used": end >= HOLDOUT_START,
            "lineup_mode": lineup_mode,
        },
        "retrospective_upper_bound": lineup_mode == "actual",
        "primary_metric": "ranked_score (lower is better)",
        "target": target,
        "baseline": BASELINE,
        "diagnostics": sorted(DIAGNOSTICS) if diagnostics else [],
        "scheduled_sample": scheduled.height,
        "excluded_no_prior_start": scheduled.height - features.height,
        "forecast_by_model": attempted,
        "common_starts": common.height,
        "glm_coefficients_by_fold": {
            name: {
                "columns": model.columns,
                "folds": {
                    str(f): b
                    for f, b in forecasts.filter(pl.col("model") == name)
                    .group_by("fold")
                    .agg(pl.col("coefficients").first())
                    .sort("fold")
                    .iter_rows()
                },
                "prior_weights": {
                    str(f): json.loads(w)
                    for f, w in forecasts.filter(pl.col("model") == name)
                    .group_by("fold")
                    .agg(pl.col("prior_weights").first())
                    .sort("fold")
                    .iter_rows()
                },
            }
            for name, model in models.items()
            if hasattr(model, "columns")
        },
        "blend_weights_by_fold": blend_weights,
        "fitted_concentration_by_fold": {
            str(m): c
            for m, c in forecasts.filter(pl.col("model") == BASELINE)
            .group_by("fold")
            .agg(pl.col("concentration").first())
            .sort("fold")
            .iter_rows()
        }
        if "concentration" in forecasts.columns
        else {},
        "summary": summary.to_dicts(),
        "paired_vs_baseline": paired,
        "coverage_note": "central 80% interval of a discrete distribution; expect above 0.80",
    }
    (path / "report.json").write_text(json.dumps(report, indent=2, default=str) + "\n")
    return report
