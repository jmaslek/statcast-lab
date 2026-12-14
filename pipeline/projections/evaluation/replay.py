"""Retrospective daily forecasts. Observed strikeouts are joined only for scoring."""

import hashlib
import json
import math
import random
from pathlib import Path
from collections import Counter
from functools import lru_cache
from itertools import accumulate

import polars as pl

from pipeline.projections.features.pregame import VERSION, build_features, forecastable

KEY = ["game_date", "game_pk", "pitcher_id"]
BF_PRIOR_STARTS = 3


@lru_cache(maxsize=256)
def coefficients(n):
    return [math.comb(n, k) for k in range(n + 1)]


def beta_binomial_log_pmf(k, n, p, concentration):
    """Binomial count whose rate is Beta with mean p and the given concentration."""
    a, b = p * concentration, (1 - p) * concentration
    return (
        math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
        + math.lgamma(k + a) + math.lgamma(n - k + b) - math.lgamma(n + a + b)
        - math.lgamma(a) - math.lgamma(b) + math.lgamma(a + b)
    )


def distribution(probability, counts, concentration=None):
    """Exact mixture over historical BF values: binomial, or beta-binomial if concentration is set."""
    if (
        not counts
        or not 0 <= probability <= 1
        or min(counts) < 0
        or min(counts.values()) <= 0
        or (concentration is not None and concentration <= 0)
    ):
        raise ValueError("Invalid strikeout probability, BF weights or concentration")
    total = sum(counts.values())
    pmf = [0.0] * (max(counts) + 1)
    if concentration is not None and 0 < probability < 1:
        for n, w in sorted(counts.items()):
            for k in range(n + 1):
                pmf[k] += w / total * math.exp(beta_binomial_log_pmf(k, n, probability, concentration))
        return pmf
    for n, w in sorted(counts.items()):
        for k, comb in enumerate(coefficients(n)):
            pmf[k] += w / total * comb * probability**k * (1 - probability) ** (n - k)
    return pmf


def matchup(pitcher, opponent, league):
    def logit(p):
        p = max(1e-8, min(p, 1 - 1e-8))
        return math.log(p / (1 - p))

    return 1 / (1 + math.exp(logit(league) - logit(pitcher) - logit(opponent)))


def predict(features, logs, concentration=None, rate=None, workload=None):
    """rate: optional function from a feature row to K per BF, replacing the matchup rate.
    workload: optional function from a feature row to BF weights {bf: weight}, replacing history."""
    history = (
        logs.filter(
            ~pl.col("suspended").cast(pl.Boolean)
            & pl.col("batters_faced").is_not_null()
            & pl.col("pitches_thrown").is_not_null()
        )
        .sort(KEY)
        .select(*KEY, "batters_faced")
        .iter_rows()
    )
    prev = next(history, None)
    league = Counter()
    by_game = {}
    output = []
    for row in features.sort(KEY).iter_rows(named=True):
        while prev is not None and prev[0] < row["game_date"]:
            _, game, pitcher, bf = prev
            league[bf] += 1
            by_game[game, pitcher] = bf
            prev = next(history, None)
        if not league or row["league_k_rate"] is None:
            continue
        if workload:
            weights = workload(row)
        else:
            weights = Counter(
                by_game[g, row["pitcher_id"]] for g in row["history_game_ids"]
            )
            for n, count in league.items():
                weights[n] += BF_PRIOR_STARTS * count / league.total()
        p = (rate or (lambda r: matchup(r["pitcher_k_rate"], r["opponent_k_rate"], r["league_k_rate"])))(row)
        pmf = distribution(p, weights, concentration)
        cdf = list(accumulate(pmf))
        output.append(
            {
                **{k: row[k] for k in KEY},
                "as_of": row["as_of"],
                "forecast_mode": row["forecast_mode"],
                "trailing_k": row["mean_k"],
                "k_per_bf": p,
                "pmf": pmf,
                "expected_k": sum(k * m for k, m in enumerate(pmf)),
                "p_6_plus": sum(pmf[6:]),
                **{
                    f"q{q}": next(i for i, x in enumerate(cdf) if x >= q / 100)
                    for q in (10, 50, 90)
                },
            }
        )
    if not output:
        raise ValueError("No eligible prior-day history for this slate")
    return pl.DataFrame(output, infer_schema_length=None)


def ranked_score(pmf, actual):
    # Include the gap when the observation exceeds historical BF support.
    return sum(
        (p - int(k >= actual)) ** 2 for k, p in enumerate(accumulate(pmf))
    ) + max(0, actual - len(pmf))


def score(predictions, labels):
    paired = predictions.join(labels, on=KEY, validate="1:1")
    if paired.height != predictions.height:
        raise ValueError("Missing strikeout labels")
    c = pl.col
    return paired.select(
        *KEY,
        "strikeouts",
        (c("expected_k") - c("strikeouts")).abs().alias("absolute_error"),
        (c("trailing_k") - c("strikeouts")).abs().alias("trailing_error"),
        (c("p_6_plus") - (c("strikeouts") >= 6).cast(pl.Float64)).pow(2).alias("brier"),
        pl.Series(
            "ranked_score",
            [
                ranked_score(p, k)
                for p, k in paired.select("pmf", "strikeouts").iter_rows()
            ],
        ),
    )


def paired_interval(paired, seed, a="absolute_error", b="trailing_error"):
    """Mean paired difference a - b, resampling whole calendar weeks."""
    weekly = (
        paired.group_by(pl.col("game_date").dt.truncate("1w").alias("week"))
        .agg(
            (pl.col(a) - pl.col(b)).sum().alias("diff"),
            pl.len().alias("n"),
        )
        .sort("week")
    )
    blocks = weekly.select("diff", "n").rows()
    if len(blocks) < 4:
        return None
    rng = random.Random(seed)
    draws = []
    for _ in range(2000):
        sample = rng.choices(blocks, k=len(blocks))
        draws.append(sum(x for x, _ in sample) / sum(n for _, n in sample))
    draws.sort()
    return [draws[50], draws[1949]]


def replay(logs, start, end, path):
    logs = logs.filter(pl.col("game_date") <= end).sort(KEY)
    scheduled = build_features(logs, start, end)
    features = forecastable(scheduled)
    if features.is_empty():
        raise ValueError("No forecastable starts: every pitcher in range lacks an earlier start")
    predictions = predict(features, logs)
    scored = score(predictions, logs.select(*KEY, "strikeouts"))
    paired = scored.drop_nulls("trailing_error")
    seed = 42
    monthly = (
        scored.with_columns(pl.col("game_date").dt.strftime("%Y-%m").alias("month"))
        .group_by("month")
        .agg(
            pl.len().alias("predicted"),
            pl.col("trailing_error").count().alias("paired"),
            pl.col("absolute_error")
            .filter(pl.col("trailing_error").is_not_null())
            .mean()
            .alias("paired_mae"),
            pl.col("trailing_error").mean().alias("paired_trailing_mae"),
            pl.col("brier").mean(),
            pl.col("ranked_score").mean(),
        )
        .sort("month")
    )
    calibration = (
        predictions.join(scored, on=KEY)
        .group_by(
            (pl.col("p_6_plus") * 10).floor().clip(0, 9).cast(pl.Int8).alias("decile")
        )
        .agg(
            pl.len().alias("n"),
            pl.col("p_6_plus").mean().alias("forecast"),
            (pl.col("strikeouts") >= 6).mean().alias("observed"),
        )
        .sort("decile")
    )
    report = {
        "history_start": str(logs["game_date"].min()),
        "training_cutoff": "strictly earlier game dates, updated daily",
        "seed": seed,
        "paired_mae_delta_95pct": paired_interval(paired, seed),
        "source_code_hash": hashlib.sha256(
            Path(__file__).read_bytes()
            + (Path(__file__).parents[1] / "features" / "pregame.py").read_bytes()
        ).hexdigest(),
        "mode": "retrospective",
        "feature_version": VERSION,
        "model": "empirical-bf-binomial-v1",
        "start": str(start),
        "end": str(end),
        "bf_prior_starts": BF_PRIOR_STARTS,
        "scheduled_sample": scheduled.height,
        "excluded_no_prior_start": scheduled.height - features.height,
        "predicted": predictions.height,
        "skipped_no_history": features.height - predictions.height,
        "paired": paired.height,
        "paired_mae": paired["absolute_error"].mean(),
        "paired_trailing_mae": paired["trailing_error"].mean(),
        "brier_6_plus": scored["brier"].mean(),
        "mean_ranked_score": scored["ranked_score"].mean(),
        "label_hash": hashlib.sha256(
            "".join(sorted(logs["source_hash"])).encode()
        ).hexdigest(),
    }
    path.mkdir(parents=True, exist_ok=False)
    monthly.write_csv(path / "monthly.csv")
    calibration.write_csv(path / "calibration.csv")
    logs.write_parquet(path / "inputs.parquet")
    report["inputs_sha256"] = hashlib.sha256(
        (path / "inputs.parquet").read_bytes()
    ).hexdigest()
    features.write_parquet(path / "features.parquet")
    predictions.write_parquet(path / "predictions.parquet")
    scored.write_parquet(path / "scores.parquet")
    (path / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report
