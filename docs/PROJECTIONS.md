# Statcast Lab prop system implementation plan

**Current step — 4E blend done; freeze before the single 2026 scoring.** Strikeout candidate for the holdout: `blend-v1` (linear pool, weights fit on earlier folds), pooled 2024–2025 RPS −0.0043 vs `glm-4b+bf+ramp-v1` (−0.0070 to −0.0018). Outs: `outs-fitted-v3` stays primary (blend ties on RPS but wins log score clearly; owner decision pending). Joint K–outs: `sim-pa-v1`. 2026 has not been scored; owner said not yet.

**Ordering principle** — Build a probabilistic projection engine first. Odds, DFS and simulation consume its distributions. No sportsbook prices are used in training or model selection.

**First milestone** — Replay one historical MLB regular-season slate. For each eligible starting pitcher, show a pregame strikeout distribution, the probability of 6+ strikeouts, the observed result and the information available at prediction time. Use 5.5 as a fixed research threshold, clearly labeled as hypothetical unless an actual quote exists.

**First product release** — A daily Props page with strikeout and outs distributions, timestamped market comparisons, and a paper ledger that can be replayed after settlement. Defer DFS, batter props, automated wagering and full-game simulations.

**Priority** — Nailing the distribution comes first. Market capture (0B) is last, with an optional low-effort trial in the first weeks of the 2027 season. Paper returns stay blank until then.

## How to use this plan

Pick the first unchecked item with its dependencies satisfied. Keep each change small enough to review independently. Check it off after its tests pass, record evidence in the work log and update the current step. Mark unavailable integration checks as pending. Track market capture alongside modeling as soon as a usable source is available.

| Step | Deliverable | Requires | Status |
|---|---|---|---|
| 0A | Coverage and join audit | Existing ClickHouse data or fixtures | Done for 2021–2025 |
| 0B | Pregame lineup and price snapshots | Source access or fixture importer | Deferred; optional trial early 2027 season |
| 1 | Official starter results and reconciled events | 0A | Done |
| 2 | Pregame features | 1 | Done except lineups |
| 3 | Replayable strikeout baseline | 2 | Done |
| 3B | Walk-forward evaluation harness | 3 | Done |
| 3C | Error decomposition, dispersion, warm start | 3B | Done |
| 4A | Advanced pitcher features | 3C | Frozen as `glm-4a-v1`; EWMA and hand splits open |
| 4B | Batter matchup features with projected lineups | 4A | Frozen as `glm-4b-v1` |
| 4C | Hierarchical Bayesian PA strikeout model | 4B, with 4D | |
| 4D | Workload, removal and joint simulation (outs) | 3C | Done: marginals from fitted models, joints from `sim-pa-v1` |
| 4E | Model comparison and ensemble | 4A–4D | Blend built; strikeout blend accepted; holdout not scored |
| 5 | Fair prices and paper settlement | 0B and 4E | |
| 6 | Daily Props page and prospective evaluation | 5 | |
| 7 | Walks, hits and batter markets | Stable 4E | |

## 0A · Audit the data first

- [x] Add a read-only `mlb props audit --season YYYY` command in `pipeline/cli.py`. Put queries and checks in `pipeline/projections/audit.py`. Use `pipeline/db.py` for ClickHouse access.
- [x] Compare completed regular-season games from `pipeline/ingest/plays.py` with distinct game IDs in `pitches`, `game_plays` and `play_runners`. Report counts by season and month, missing games, duplicates and null IDs. A game without runner events warrants inspection, not automatic exclusion.
- [x] Test pitch uniqueness on game, at-bat and pitch number. Verify how Statcast at-bat numbers map to StatsAPI play indices using batter, pitcher and inning. Count ambiguous and unmatched rows before joining. Check for row multiplication after joins.
- [x] Add deterministic tests covering a duplicate pitch, a missing game, two games on the same date and an unmatched play. Report missing sources separately from valid zero counts.
- [x] Run on one month and then all available seasons. 2021–2024 and 2026 audited on 2026-12-13 (see work log); 2025 earlier. 2026 is the confirmed holdout: coverage checked, no model scored on it.

**Done when** a second run on unchanged inputs produces the same counts, and every discrepancy is quantified. If ClickHouse is unavailable, finish the fixture tests and keep the live audit open.

### Run and interpret the audit

```sh
uv run mlb props audit --season 2025 --month 4 > /tmp/props-2025-04.json
uv run mlb props audit --season 2025 > /tmp/props-2025.json
```

Repeat the second command for each available season. Compare two runs on unchanged inputs. The command reads ClickHouse and the MLB schedule without writing to either. The JSON summary covers the requested period, with distinct game IDs across months. Monthly details list missing and extra IDs. A missing runner record is a review flag.

- `complete` means all sources responded. Inspect discrepancies even when true. Missing tables or failed queries yield partial JSON and a nonzero exit. An unreachable database stops the command before any report is produced.
- `alignment_by_offset` tests whether play index equals Statcast at-bat number minus 0 or 1. Compare unique matches after checking batter, pitcher and inning. Context mismatches are a subset of unmatched pitches. Investigate substitutions and plays without pitches before excluding data.
- `extra_join_rows` measures inflation from joining on game and adjusted index alone. Duplicate rows count copies beyond the first per key. Raw reads include unmerged ClickHouse replacements, so inspect duplicates before recommending a backfill.
- Game counts establish presence only. Phase 1 reconciles within-game completeness against official results.

### April 2025 pilot and historical load

Two equivalent runs returned 391 distinct games in each source, 114,767 pitches, 29,457 plays and 38,572 runner records. No duplicate keys, null or zero IDs, or extra join rows. Two games completed early due to rain (778189 and 778370) required accepting final status FR.

Use `game_pk` and `at_bat_number = at_bat_index + 1`. The zero offset produced no full context matches. Offset one matched 114,733 pitches on batter, pitcher and inning. Flag 25 pitcher mismatches across 11 at-bats and 9 batter mismatches across 3 at-bats. Six plays lacked a full context match, five involving baserunning outs and one strikeout. Retain them for Phase 1 reconciliation.

The historical loader uses a local writer lock, skips existing game IDs independently per table and checks for missing IDs at season end. It includes pitches, plays, runner events and both starter labels. Downloads use five workers, 10s connect and 45s read timeouts (30s for the schedule), and up to three attempts on transient errors. After the first pass it rechecks incomplete seasons once. It cannot detect partial rows within a game. Check `/tmp/statcast-backfill-2021-2026.log` and confirm the previous job stopped before restarting. Never overlap this with the append-only pitch backfill.

```sh
uv run python -m pipeline.projections.backfill 2025 2024 2023 2022 2021 2026
```

This session used temporary SOCKS dependencies (`socksio`, `pysocks`) for the environment proxy. After ingestion, repeat the audit for each season. Treat 2026 as a provisional holdout pending coverage checks.

## 0B · Start preserving pregame information

- [ ] Assess provider coverage, historical depth, cost, retention rights, timestamps and market identifiers before choosing a feed. Start with a file importer and saved test fixtures. Keep credentials outside the repo.
- [ ] Capture schedule revisions, probable starters and projected or confirmed batting orders. Store game ID, source, source event time when available, first observed UTC time and status. Preserve revisions.
- [ ] Capture both sides of each offer with book, provider event and player IDs, normalized MLB IDs, market, line, side, original price, decimal price, quote time, observation time and offer status. Retain alternative lines separately.
- [ ] Resolve IDs by game and participant. Quarantine ambiguous names, doubleheaders and unmapped events. Deduplicate retries without losing genuine quote changes.

**Done when** a replay can retrieve the last eligible snapshot at a cutoff, reject a later change and reproduce an earlier price after reimport. If historical quotes are unavailable, continue model evaluation and start prospective capture. Leave historical returns blank.

## 1 · Build trusted outcomes

- [x] Add `pipeline/ingest/boxscores.py` and `pipeline/projections/datasets/`. Register new ClickHouse tables in `pipeline/schema.py`. Preserve source versions or checksums for corrections.
- [x] Build `pitcher_game_logs` from official box scores, one starter per game and fielding team. Include game, date, team, opponent, home/away, pitcher, handedness, K, outs, BF, pitches, walks, hits, HR and earned runs. Convert baseball innings to integer outs, so 5.2 means 17. Keep unknowns null.
- [x] Derive plate appearances and workload events from plays, runner movements and pitches. Track pitcher changes within a PA, cumulative pitches, outs, score and times through the order. Keep state before each decision separate from the next outcome.
- [x] Reconcile derived totals against official results. Flag openers, bulk relievers, shortened or suspended games, early exits and missing tracking. Keep genuine short starts. Never exclude a starter based on a poor realized workload.
- [x] Test dropped third strikes, strikeout double plays, pickoffs, intentional walks, interference, mid-PA substitutions, zero-out starts and corrected games.

**Done when** each eligible completed game has two distinct team starter records, all official K and outs agree with stored labels, and derived discrepancies have reason codes and counts. Rebuilding the same range must leave logical row counts unchanged.

### Starter log workflow

Run `uv run mlb init-db` once to register the new table. Use `FINAL` when reading `pitcher_game_logs`. Each game and side has a versioned starter label. Rerunning a refresh compares source hashes and inserts only new or corrected rows.

```sh
uv run mlb props starts --start 2025-04-01 --end 2025-04-30 --refresh
uv run mlb props starts --start 2025-04-01 --end 2025-04-30 --events /tmp/starter-events.parquet
```

Without `--refresh`, checks use local data only. The optional Parquet export is one row per starter and play segment, including runner-only events. Only use pre-event columns at a decision point. The inning score is represented by the game score entering each play. Order pass is estimated from prior BF. A mid-PA change is informational. Other flags exit nonzero, including if the requested export has already been written. Filter out missing tracking before using pitch counts or their cumulative values.

Short starts (under nine outs) are retained. A start of six outs or fewer followed by a reliever recording nine or more outs is a possible opener. These are retrospective review flags, never pregame inputs. Exclude suspended games from historical features until their actual completion is known. Game 777861 began May 19 and resumed May 21. The resumed backfill recovered all 332 pitch rows and verified starter totals of 42 and 53. Joining on game ID avoids splitting resumed games by date.

### Validation on March 18 through June 23, 2025

- 1,174 games, 2,348 distinct game/team starters, 52,218 starter play segments. Every official strikeout, out and BF total matched. All 2,348 pitch totals matched after recovering game 777861.
- 12 mid-PA changes flagged. Five inherited walks and three advisory or steal events accounted for the initial eight BF differences.
- April alone had 782 starts and 17,403 segments. Repeated refreshes inserted zero additional rows. All four totals matched on all starts.

## 2 · Make pregame features reproducible

- [x] Define the first forecast cutoff as 60 minutes before scheduled first pitch using the schedule known then. Store UTC `as_of`, forecast mode, starter status and feature version. In historical data without publication times, use a separate retrospective mode with prior completed days only, excluding unresolved suspended games.
- [x] Build rolling Polars features in `pipeline/projections/features/`. Start with shrunk pitcher K/BF, opposing team K rate by handedness, trailing BF and pitch counts, days of rest and league context. Fit shrinkage and fallback rates on training data only.
- [x] Reuse definitions from `pipeline/compute/arsenal.py` and `platoon_splits.py`. Recompute from eligible history. The current season tables and materialized views can include future games.
- [ ] Use lineup features only when available by the cutoff. Fall back to team rates and expose that choice. Keep actual starter and lineup analyses separately labeled if pregame records are missing.
- [x] Test a rookie, an early-season start, a same-day doubleheader, a late scratch and a future-data mutation. Appending future games or late announcements must leave prior features unchanged.

**Done when** one forecast can be traced back to eligible inputs and reproduced from a clean run. Never mix retrospective forecasts into prospective paper results.

### Retrospective v1

The feature builder uses actual starters. UTC midnight is a date boundary, not a verified publication timestamp. Restrict history to strictly earlier game dates. Exclude suspended starts and starts lacking official BF or pitch counts from historical windows. Retain these games as forecast targets. The cutoff helper accepts full timestamped revisions at least 60 minutes before the known scheduled time. Live lineup capture and batter-level features are still pending.

Use the last 10 eligible starts per pitcher and the last 30 opposing team games against starters of the same hand. Both K rates receive a fixed prior of 100 BF at the expanding league starter rate. Cold starts use the league rate, or remain unavailable before the first prior game. The workload features include rest days since the last eligible start, ignoring relief work. Incomplete tracking excludes that start from pitch metrics only. Four-seam velocity, usage, whiff and CSW features are available for later experiments.

```sh
uv run mlb props features --start 2025-04-01 --end 2025-04-30 --output /tmp/april-features.parquet
```

## 3 · Ship the first historical replay

- [x] Implement a trailing-start mean as a point benchmark. For a distributional baseline, sample BF from prior starts with a league fallback and mix binomial K distributions over BF using a shrunk league-adjusted matchup rate. Never supply realized BF.
- [x] Save the discrete probability mass function, expected K, quantiles and P(K ≥ 6). Test nonnegative mass summing to one, monotone tails, cold starts and deterministic reruns.
- [x] Build expanding-window evaluation in `pipeline/projections/evaluation/`. Moved to 3B.
- [x] Compare on identical starts with paired intervals. Moved to 3B.
- [x] Persist a run manifest. Moved to 3B. Add a model artifact reference once a model has saved parameters.

**Done when** a single command replays a slate and a season report compares both baselines out of sample. A fixed-threshold score measures forecasting quality only.

### Reproduce the 2025 research baseline

```sh
uv run mlb props replay --history-start 2025-03-18 --start 2025-03-18 --end 2025-09-28 --output /tmp/replay-2025
```

Choose a new directory per run. The output includes the historical inputs, features, forecast PMFs and scores in separate Parquet files, monthly errors and calibration bins in CSV, and a JSON report. To replay one slate, use the same date for start and end. Pin history explicitly during a backfill. A replay uses the available starter logs and does not verify schedule coverage automatically.

The model adds pitcher and opponent log odds and subtracts the league log odds. It mixes binomial counts over the pitcher's historical BF distribution with three additional starts weighted by the empirical league BF distribution. Both components update daily. No realized BF enters the forecast. The comparison uses the mean K over up to ten prior starts. The two opening-day starters lacked league history and were skipped.

| 2025 research result | Value |
|---|---:|
| Forecasts / starts | 4,856 / 4,858 |
| Paired starts | 4,489 |
| Mean absolute error, model / trailing | 1.8415 / 1.9167 |
| Model minus trailing, 95% paired weekly bootstrap interval | −0.119 to −0.042 K |
| May–September MAE, model / trailing | 1.8237 / 1.8666 |
| Brier score for 6+ K | 0.2145 |
| Mean ranked probability score | 1.3108 |

April accounted for 51.5% of total paired error reduction. In the 10–20% forecast bin, 689 starts averaged 15.7% predicted and 24.1% observed. Test prior-season warm starts, a pitcher-only comparison and out-of-fold calibration before interpreting this as an improvement in market pricing. The evaluation is retrospective and uses a hypothetical 5.5 threshold. The next tasks are monthly training folds, reliability plots and a complete revision manifest.

## 3B · Walk-forward evaluation harness

- [x] `mlb props evaluate` in `pipeline/projections/evaluation/compare.py`. Folds are calendar months. A model receives the fold start and may fit parameters only on earlier starts. Daily updating from completed prior days is allowed because it is pregame information.
- [x] Score every model on the intersection of starts all models forecast. Report forecasts per model so skips are visible.
- [x] Metrics: ranked probability score (primary), log score, MAE of the mean, Brier for K ≥ 3 through 9, randomized PIT histogram, central 80% coverage, reliability by decile for each threshold, and segments by season, month and prior-start count. Paired weekly-block bootstrap intervals against the baseline for RPS and log score.
- [x] Manifest with git commit and dirty flag, source hash, input and label hashes, feature version, dates, seed and holdout policy. Forecasts are stored without results.
- [x] Lock 2026: `replay` and `evaluate` refuse end dates in 2026 unless `--holdout` is passed.

```sh
uv run mlb props evaluate --history-start 2024-03-01 --start 2025-03-18 --end 2025-09-28 --output <new dir>
```

A model is a function `(fold_features, logs, fold_start) -> frame of KEY + pmf`. Register it in `MODELS`, or in `DIAGNOSTICS` if it uses information unavailable before the game.

## 3C · Find where the error is

- [x] Diagnostic with realized BF and the baseline rate. It is not a forecast and never enters model selection.
- [x] Warm start with prior-season history, compared on identical starts.
- [x] Beta-binomial dispersion fitted inside each fold by maximum likelihood on earlier starts given their realized BF. Accepted as `beta-binomial-v1`, the new baseline for paired intervals.
- [x] Warm-start history is the default reference: use `--history-start 2022-03-01` for 2024 and 2025 evaluations.

### 2025 results (history from 2025-03-18 unless noted)

| Model, 4,489 common starts | RPS | Log score | MAE | Brier 6+ | 80% coverage |
|---|---:|---:|---:|---:|---:|
| Baseline (empirical BF × binomial) | 1.2951 | −2.2469 | 1.8415 | 0.2155 | 0.823 |
| Trailing mean as Poisson | 1.3572 | −2.3494 | 1.9167 | 0.2226 | 0.823 |
| Diagnostic: realized BF | 1.2324 | −2.1994 | 1.7562 | 0.2091 | 0.823 |

- **Workload ceiling.** Knowing BF exactly improves RPS by 0.063 (95% interval −0.076 to −0.048), 4.8%. A real workload model will get a fraction of that. Rate quality is the bigger lever for strikeouts, so 4A precedes 4D. 4D is still required for outs.
- **Dispersion.** Baseline PIT bins run 584, 429, 447, 387, 411, 416, 433, 393, 425, 564 against 449 expected per bin. Both tails are overfull, so the forecasts are too narrow. The realized-BF diagnostic is also U-shaped (591 and 564), so the missing spread comes from the strikeout rate, not only BF. This is consistent with the underconfident 10–20% bin for 6+ K.
- **Warm start.** Adding 2024 history improves the baseline on the same 4,489 starts from 1.2951 to 1.2826 RPS. April moves from 1.363 to 1.321 and May from 1.291 to 1.271. Later months change by under 0.005. Over the full warm sample (4,717 starts) the baseline beats trailing Poisson by 0.021 to 0.045 RPS.
- **Experience.** RPS is worst with one to four prior starts (1.338) and similar for 5–9 and full windows (about 1.28). Shrinkage for small samples matters most there.
- **Dispersion accepted.** With 2024 history, the fitted concentration is 75 in every fold (cold history: 38 rising to 75). PIT bins become 469, 446, 482, 457, 501, 500, 497, 452, 458, 455 against 472 expected. Against the binomial version on the same starts, RPS improves by 0.0007 to 0.0042 and log score by 0.004 to 0.013. 6+ K forecasts of 10–20% still average 16% against 20% observed.
- A fitted concentration remains well below infinity even for simulated constant true rates, because the estimated rate is noisy. The term absorbs estimation error as well as real game-to-game variation.

## 4A · Advanced pitcher features

Recompute every feature per start from `pitches` and roll it with the same strictly-prior `_prior` join. Never read the season tables. Each feature group enters the model alone first, then cumulatively.

- [x] Rate model that can take features: `pipeline/projections/models/glm.py`. A ridge-penalized binomial GLM on start-level K out of BF, with the baseline matchup log odds as an offset, fitted by Newton steps in numpy at each fold start. Features are standardized on the training fold. Fewer than 200 training starts keep the baseline rate. The beta-binomial concentration is refit on the GLM's rates. Variants are registered by feature group in `compare.py`, and per-fold coefficients are saved in the report.
- [x] Per-feature shrinkage. Each ratio feature is pulled to the training-fold league value with a prior weight chosen from 0–1,600 denominator units by training likelihood, one feature at a time (`glm.RATIOS`, `glm.shrink`). Chosen weights vary between folds, so the likelihood is flat in them.
- [ ] Exponential weighting by BF instead of a 10-start window. Fit the half-life inside folds.
- [x] Existing features as a first ablation: reweighting of the shrunk pitcher and opponent rates, then whiff, CSW, four-seam usage and velocity, walk rate, then rest days and home. Results below.
- [x] Swinging strike per pitch. Rejected.
- [x] Command group: zone rate, chase rate, first-pitch strike rate. Rejected.
- [x] Two-strike put-away: strikeouts per two-strike PA from pitch events (99.9% of official K). Accepted.
- [x] Velocity: FF/SI velocity and last start minus the 10-start window. Neutral, left out. The delta coefficient is consistently positive (+0.02) but does not move scores.
- [x] Arsenal: breaking and offspeed usage, four-seam induced vertical break, extension, pooled within-start release spread. Accepted.
- [ ] Exponential weighting by BF instead of a 10-start window.
- [ ] Handedness: whiff and K rate against LHB and RHB, weighted by the projected lineup's handedness mix. Needs 4B lineups.

**Done when** each group has an ablation row in an `evaluate` report on 2024–2025 with paired intervals, and the accepted set is frozen with a feature version.

### First GLM ablation, 2025 with 2024 history (4,717 common starts)

| Model | RPS | Log score | MAE | Paired RPS vs beta-binomial, 95% |
|---|---:|---:|---:|---|
| Beta-binomial baseline | 1.2768 | −2.2241 | 1.8207 | |
| + reweighted pitcher and opponent rates | 1.2707 | −2.2194 | 1.8118 | −0.0097 to −0.0025 |
| + whiff, CSW, four-seam usage and mph, walk rate | 1.2652 | −2.2156 | 1.8017 | −0.0191 to −0.0047 |
| + rest days and home | 1.2599 | −2.2116 | 1.7941 | −0.0250 to −0.0097 |

- Coefficients per standard deviation are stable across all seven folds. Whiff (+0.02 to +0.05), CSW (+0.02 to +0.03), four-seam usage (+0.03 to +0.05) and velocity (+0.06) are positive. Walk rate and rest days are near zero. Home is +0.04, possibly a park or home-field effect that 4B park context should absorb.
- The pitcher and opponent deviations get negative weights (about −0.09 and −0.05 with pitch features). The fixed 100 BF prior under-shrinks once pitch-level skill is present.
- Pitchers with one to four prior starts get worse (RPS 1.305 against 1.291 for the baseline). Their pitch features are unshrunk. Per-feature shrinkage comes next.
- 6+ K reliability is now under-forecast at both ends (16.5% against 18.9% in the 10–20% bin, 54% against 58% in the 50–60% bin). This threshold mixes in workload, so check K-per-BF calibration before adjusting.
- All variants were chosen and compared on 2025. Treat 2025 as validation data from here on, and freeze the selection before touching the holdout.

### Shrinkage and feature groups, 2024 and 2025 with history from 2022

Per-feature shrinkage (`glm-shrunk-v1`) fixed the small-sample problem on 2025: RPS for pitchers with one to four prior starts went from 1.2994 to 1.2843 (baseline 1.2905). Each new group was then added alone to `glm-shrunk-v1`. Paired RPS difference against `glm-shrunk-v1`, negative is better:

| Added group | 2024 | 2025 | Pooled, 95% |
|---|---:|---:|---|
| Swinging strike per pitch | +0.0009 | −0.0000 | −0.0000 to +0.0009 |
| Zone, chase, first-pitch strike | +0.0009 | +0.0003 | −0.0000 to +0.0012 |
| Two-strike put-away | −0.0005 | −0.0012 | −0.0015 to −0.0001 |
| Velocity and last-start change | −0.0010 | −0.0000 | −0.0020 to +0.0011 |
| Arsenal, movement, extension, release | −0.0010 | −0.0005 | −0.0014 to −0.0001 |
| All groups | −0.0021 | −0.0008 | −0.0034 to +0.0006 |

| Frozen `glm-4a-v1` | RPS | Beta-binomial RPS | Paired vs beta-binomial, 95% | Log score gain |
|---|---:|---:|---|---|
| 2024 (4,746 starts) | 1.2588 | 1.2742 | −0.0225 to −0.0076 | +0.0069 to +0.0175 |
| 2025 (4,752 starts) | 1.2555 | 1.2753 | −0.0275 to −0.0128 | +0.0097 to +0.0204 |

- Collinear rates trade weight between folds (whiff per swing and swinging strike per pitch flip signs early in 2025). Coefficients are for prediction, not interpretation.
- Gains are concentrated in pitchers with a full 10-start window. The 2025 one-to-four bucket (290 starts) is 1.2965 against 1.2907 for the baseline; 2024 (338 starts) is 1.2103 against 1.2408.
- The realized-BF diagnostic still beats `glm-4a-v1` by about 0.04 RPS in 2025. Workload (4D) is now a comparable lever to further rate work.

## 4B · Batter matchup features

`pipeline/projections/features/matchup.py`, enabled by `mlb props evaluate --lineups projected` (the default). Columns prefixed `pre_` must be pregame-legal and pass through `build_features`.

- [x] Projected lineup: the first nine distinct batters by plate appearance order in the opponent's most recent earlier game against a starter of the same hand. `--lineups actual` uses the lineup that played and marks the run `retrospective_upper_bound`. Coverage is 9,712 of 9,714 starts in 2024–2025; projected and actual features correlate 0.85–0.91.
- [x] Batter K% against the starter's hand over the prior 730 days, shrunk with 100 PA. Batter and pitcher whiff per swing by pitch group (fastball FF/SI/FC, breaking, offspeed), shrunk with 50 swings. Lineup slots weighted 3,3,3,3,3,2,2,2,2 by expected PAs against a starter.
- [x] Mix exposure: Σ over groups of (pitcher usage − league usage) × batter whiff deviation, averaged over the lineup.
- [x] Interaction: Σ usage × (pitcher's group whiff relative to his own mix level) × (batter's group whiff relative to his own level). An uncentered first version correlated −0.13 with K/BF because lineup regulars whiff less than league and the product inherited pitcher quality; centering fixed that.
- [ ] Fit the batter and pitcher priors inside folds instead of fixed values.
- [ ] Finer pitch types (four-seam vs sinker) or location only if a coarse interaction ever shows signal. It does not yet.

### Results, 2024 and 2025 with history from 2022

Split-half reliability in 2024 justified the attempt: batter whiff per swing by group r = 0.67–0.73, and 0.25–0.50 after removing the batter's overall level (fastball strongest). Pitcher fastball and breaking whiff rates are nearly unrelated (r = 0.04).

| Paired RPS, pooled 2024–2025, 95% | Projected lineups | Actual lineups (upper bound) |
|---|---|---|
| + lineup K% and whiff vs `glm-4a-v1` | −0.0072 (−0.0101 to −0.0045) | −0.0121 (−0.0165 to −0.0079) |
| + mix exposure vs lineup only | −0.0010 (−0.0018 to −0.0002) | −0.0017 (−0.0027 to −0.0007) |
| + interaction vs mix | +0.0000 (−0.0000 to +0.0001) | +0.0000 (−0.0001 to +0.0002) |
| Interaction alone vs `glm-4a-v1` | +0.0001 (−0.0000 to +0.0002) | +0.0000 (−0.0001 to +0.0002) |

| `glm-4b-v1` | RPS | `glm-4a-v1` | Beta-binomial |
|---|---:|---:|---:|
| 2024 | 1.2499 | 1.2588 | 1.2742 |
| 2025 | 1.2479 | 1.2555 | 1.2753 |

- The team K% offset weight drops from about −0.05 to −0.11 once the lineup is known: the lineup replaces the team rate rather than adding to it.
- Matchups are additive in this data. A lineup that whiffs, and one exposed to the pitch types a pitcher leans on, raise strikeouts; whether those pitch types are the pitcher's relative best adds nothing at three coarse groups.
- Actual lineups beat projected by about 0.005 RPS, so 0B lineup capture is worth doing before 2027 forecasts.

## 4C · Hierarchical Bayesian PA model

`logit p_ij = α + u_pitcher + v_batter + βᵀX_ij + γ_matchup` with partial pooling across pitchers and batters.

- [ ] Fit on aggregated binomial cells (pitcher × batter-hand × season, then pitcher × batter) rather than one row per PA, to keep PyMC or nutpie fits in minutes. Refit at each fold start.
- [ ] Propagate posterior uncertainty in p into the count distribution. This should also fix the dispersion gap from 3C.
- [ ] Benchmark against the 4A/4B GLM and CatBoost on identical folds. Check R-hat, effective sample size and posterior predictive fit before promotion.

## 4D · Workload, removal and joint simulation

- [x] Fitted BF distribution for strikeouts (`pipeline/projections/models/workload.py`). Ridge regression for mean BF, fitted per fold, on trailing BF and pitches, last start's BF and pitches, starts so far this season (0 if the last start was in an earlier season), rest days, prior starts, K and walk rates and home. The shape is the training fold's empirical residuals shifted to each start's mean, so short starts keep their real frequency. Used by `glm-4b+bf-v1`.
- [x] Eligibility: forecast only starts with at least one earlier eligible start (`pregame.forecastable`), and fit on the same population. Owner decision after the calibration check below; reports count `excluded_no_prior_start`.
- [x] Trailing empirical outs distribution as the outs baseline: `mlb props evaluate --target outs`, model `outs-trailing-empirical-v1` (last ten starts plus three pseudo-starts at the earlier-days league distribution). Brier thresholds 12–21 outs.
- [x] Fitted outs distribution, `outs-fitted-v2`: the same ridge mean and residual method as BF. Version 2 for both workload models draws residuals from the training starts in the same predicted-mean decile and adds day of year.
- [x] PA outcomes, pitches per outcome and removal after each PA (`pipeline/projections/models/simulate.py`). Strikeout chance from `glm-4b+bf+ramp-v1`, drawn per outing from a beta with the fitted concentration; walk/HBP from the pitcher's walk rate shrunk with 200 BF; outs and pitches per PA type sampled from earlier starter PAs, with ball-in-play outs split by whether a double play is possible; baserunning outs between PAs added per baserunner. Removal: fold-fitted logistic hazard on pitch count, excess over the pitcher's norm, BF, third time through, inning end, baserunners overall and this inning, outs, rest, last start and ramp-up. Complete games are excluded from hazard training.
- [x] Sequential simulation with inning boundaries and a 27-out end. Approximations: no base state or score, baserunners stand in for runs, no walk-offs or injuries.
- [x] Deterministic seeds per fold and chunk; `simulate` returns joint draws of K, outs, BF and pitches. Checked: BF and pitch percentiles match actual (May 2025: BF 18/23/27 at the 10th/50th/90th percentile in both, pitches 71/90/102 vs 72/90/101), outs per BF 0.710 vs 0.715, and K–outs joint frequencies (below).
- [ ] Outs bias of +0.19 per start over full seasons; joint draws are not yet saved in run outputs.

**Done when** the simulator beats both simple baselines on the same folds for each target. Keep the simpler forecast for any target where it does not.

### Simulation results, 2024 and 2025 with history from 2022

Run with `mlb props evaluate --sim-events <export from mlb props starts --events>`.

| `sim-pa-v1` against the current model, pooled | Paired RPS, 95% | Log score | Middle-80% (sim / current) | Mean bias |
|---|---|---|---|---|
| Strikeouts vs `glm-4b+bf+ramp-v1` | −0.0008 to +0.0032 (tie) | −0.0075 to −0.0023 | 0.802 / 0.810 | +0.11 K |
| Outs vs `outs-fitted-v3` | +0.0108 to +0.0244 (worse) | +0.0071 to +0.0454 | 0.813 / 0.813 | +0.19 outs |

Per the rule above, the fitted models stay for single markets. Joint outcomes, 2025 April–September, 4,624 starts:

| Event | Observed | Simulation | Product of marginals |
|---|---:|---:|---:|
| 4+ K and 12+ outs | 0.651 | 0.665 | 0.632 |
| 5+ K and 15+ outs | 0.448 | 0.447 | 0.394 |
| 6+ K and 18+ outs | 0.208 | 0.213 | 0.162 |
| 7+ K and 18+ outs | 0.147 | 0.151 | 0.106 |

The simulation's Brier score is lower for every pair (for example 0.1493 vs 0.1517 at 6+ and 18+). Mean within-start correlation of K and outs in simulation is 0.41. Use the simulation for any combined K and outs quantity (same-game combinations, DFS points); multiplying marginals understates joint upside by about 25%.

### Fitted BF, 2024 and 2025 with history from 2022

| Paired RPS vs `glm-4b-v1` | 2024 | 2025 | Pooled, 95% |
|---|---:|---:|---|
| `glm-4b+bf-v1` | −0.0059 | −0.0061 | −0.0097 to −0.0022 |
| Diagnostic: realized BF | −0.0428 | −0.0329 | −0.0494 to −0.0262 |

Log score improves by −0.0002 to +0.0056 pooled, so that interval includes zero. Accepted on RPS, the predeclared primary metric. The fitted mean captures about 16% of the realized-BF gap; the rest is in-game variation that a removal model has to explain.

| Strikeout model progression | 2024 RPS | 2025 RPS |
|---|---:|---:|
| Original replay (binomial over last BF) | 1.2761 | 1.2776 |
| Beta-binomial | 1.2742 | 1.2753 |
| `glm-4a-v1` pitcher features | 1.2588 | 1.2555 |
| `glm-4b-v1` + lineup and mix | 1.2499 | 1.2479 |
| `glm-4b+bf-v1` + fitted BF | 1.2440 | 1.2417 |
| `glm-4b+bf-v2` decile residuals | 1.2420 | 1.2433 |

### Outs, 2024 and 2025 with history from 2022

| Model | 2024 RPS | 2025 RPS | 2024 log | 2025 log | MAE 2024 / 2025 |
|---|---:|---:|---:|---:|---|
| `outs-trailing-empirical-v1` | 2.1605 | 2.1334 | −2.840 | −2.807 | 2.97 / 2.92 |
| Fitted v1, one residual pool | 2.0703 | 2.0317 | −2.712 | −2.695 | 2.87 / 2.81 |
| `outs-fitted-v2`, decile residuals | 2.0450 | 2.0117 | −2.528 | −2.506 | 2.86 / 2.81 |

- Starter outs did not drift: 15.4–15.7 per start in every season 2022–2025. v1 was biased by month (−0.4 in March, +0.4 to +0.6 in September) and borrowed the long right tail of short-outing starts for deep-outing ones; 16+ outs forecasts of 50–60% came in at 48%.
- v2 against v1, pooled: RPS −0.0283 to −0.0171 and log score +0.17 to +0.20. 16+ outs at 55% forecast now land at 51% (2024) and 52% (2025). Monthly bias is −0.1 to +0.4.
- For strikeouts the v2 workload change is neutral (pooled RPS −0.0017 to +0.0012). One workload method serves both targets.

### Calibration by experience and the debut exclusion

Randomized PIT on 2024–2025 by career starts since 2022. Strikeouts: middle-80% hit rate 0.80–0.82 and PIT variance 0.079–0.083 in every bucket (0–4, 5–14, 15–39, 40+), so spread is right or slightly wide, including for pitchers with few starts. Outs is similar except debuts.

Debut starts (no earlier start in history; 110 in 2024, 106 in 2025) were biased, not too narrow: 4.4 K forecast against 3.2–3.3 actual, 13.8 outs against 10.8, middle-80% hit rate 0.61–0.71. They average 61 pitches and 15–16 BF, and 28% end at six outs or fewer (call-ups, openers, spot starts). They had also been missing from the strikeout comparison set because the trailing benchmark cannot forecast them. Decision: exclude them from forecasts and training.

Early-season starts (2024–2025, after the debut exclusion) are biased but well spread. Forecast minus actual by the pitcher's start number this season, 1st through 5th: K +0.02, +0.32, +0.37, +0.32, +0.20; outs −0.27, +0.64, +0.35, +0.31, +0.18; sixth and later −0.02 and −0.01. Middle-80% hit rate 0.79–0.81 throughout. By calendar week the opening weeks look normal, so the effect follows the pitcher's own ramp-up. Fourteen starts with no eligible history row (likely suspended games) were badly over-forecast (+2.1 K, +5.9 outs) and need a settlement-rule decision.

- [x] Model the ramp-up: one indicator per start for a pitcher's first five starts of a season, in the workload model (`outs-fitted-v3`, `glm-4b+bf-v3`) and in the rate GLM (`glm-4b+bf+ramp-v1`, group `ramp`).

| Ramp-up, 2024–2025 pooled | Bias by start 1–6+ (forecast − actual) | Paired RPS vs previous |
|---|---|---|
| Outs, workload indicators | −0.28, +0.25, +0.20, +0.39, +0.07, +0.02 (was −0.27, +0.64, +0.35, +0.31, +0.18, −0.01) | −0.0059 to −0.0006 |
| K, workload indicators only | +0.02, +0.23, +0.31, +0.29, +0.18, −0.01 | −0.0011 to +0.0001 |
| K, plus rate indicators | +0.04, −0.04, +0.09, +0.14, +0.17, +0.04 | −0.0020 to −0.0000; log +0.0000 to +0.0015 |

Most of the strikeout ramp-up is in the rate, not the workload. `glm-4b+bf+ramp-v1` is the current strikeout model: RPS 1.2402 (2024) and 1.2406 (2025). The no-bet rule for the first five starts stays.

| After exclusion | 2024 RPS | 2025 RPS |
|---|---:|---:|
| `glm-4b+bf-v2` | 1.2417 | 1.2422 |
| `outs-fitted-v2` | 2.0033 | 1.9700 |
| `outs-trailing-empirical-v1` | 2.1137 | 2.0798 |

## 4E · Model comparison and ensemble

- [x] Primary score is RPS; acceptance needs a pooled 2024–2025 paired RPS interval below zero with calibration (middle-80% hit rate) staying within about 0.02 of nominal.
- [x] Linear pool of PMFs, `blend-v1` (`compare.add_blend`, `evaluate --blend`). Weights maximize mean log score by EM on earlier folds' out-of-sample forecasts and outcomes only; the first fold of a run uses equal weights. Components: strikeouts `glm-4b+bf+ramp-v1`, `exp-k+context+stuff-v1`, `sim-pa-v1`, `beta-binomial-v1`; outs `outs-fitted-v3`, `sim-pa-v1`, `outs-trailing-empirical-v1`. Run continuously from 2023-03 so 2024–2025 folds have at least a season of blend history:

```sh
uv run mlb props evaluate --blend --context --stuff <stuff.parquet> --sim-events <events.parquet> \
  --history-start 2022-03-01 --start 2023-03-01 --end 2025-11-30 --output <dir>
uv run mlb props evaluate --blend --target outs --sim-events <events.parquet> \
  --history-start 2022-03-01 --start 2023-03-01 --end 2025-11-30 --output <dir>
```

- [ ] Freeze, then evaluate 2026 once with `--holdout`. Not yet: owner instruction (2026-12-13). Scoring 2026 needs a stuff model for 2026 trained on 2021–2025 (`mlb props stuff --seasons 2026` is currently refused by design) and the starter PA export extended through 2026.

### Blend results, 2024–2025 starts (9,498), paired against the current model

| Strikeouts | RPS | Log score | Middle-80% | Bias | Paired RPS, 95% | Paired log, 95% |
|---|---:|---:|---:|---:|---|---|
| `glm-4b+bf+ramp-v1` (current) | 1.2404 | −2.1964 | 0.810 | +0.05 | | |
| `exp-k+context+stuff-v1` | 1.2380 | −2.1935 | 0.805 | +0.03 | −0.0058 to +0.0010 | +0.0006 to +0.0053 |
| `sim-pa-v1` | 1.2416 | −2.2013 | 0.800 | +0.11 | −0.0008 to +0.0032 | −0.0075 to −0.0023 |
| `blend-v1` | **1.2360** | **−2.1925** | 0.807 | +0.04 | **−0.0070 to −0.0018** | +0.0021 to +0.0057 |

By season, `blend-v1` vs current: 2024 −0.0066 (−0.0103 to −0.0028), 2025 −0.0020 (−0.0054 to +0.0010). Weights barely move after mid-2023: about 0.69–0.74 context+stuff, 0.14–0.16 simulation, 0.08–0.12 current GLM, 0.03–0.05 beta-binomial. The blend is the first use of the 4F/4G candidates that clears the bar; the simulation contributes even though it loses alone.

| Outs | RPS | Log score | Middle-80% | Bias | Paired RPS vs `outs-fitted-v3`, 95% | Paired log, 95% |
|---|---:|---:|---:|---:|---|---|
| `outs-fitted-v3` (current) | 1.9834 | −2.5002 | 0.810 | +0.06 | | |
| `sim-pa-v1` | 2.0011 | −2.4755 | 0.816 | +0.19 | +0.0108 to +0.0244 | +0.0071 to +0.0454 |
| `blend-v1` | 1.9826 | **−2.4515** | 0.816 | +0.13 | −0.0051 to +0.0034 | **+0.0321 to +0.0683** |

Outs blend weights settle near 0.40 fitted, 0.52 simulation, 0.08 trailing. It ties on RPS, so by the rule `outs-fitted-v3` stays primary. The large log-score gain means the blend's tails are better (relevant for alternate lines); the owner can choose to promote it.

## Research notes (2026-12-13) and experiments 4F–4G

A review of published and practitioner work asked whether this approach makes sense and what established alternatives exist. Sources are mostly practitioner blogs plus a few papers, so treat them as directional. The table records why each design choice stands or what it motivated; code comments point here.

| Question | Finding | Consequence |
|---|---|---|
| Is K = BF × K/BF with a matchup rate standard? | Sportsbook lines are built as expected BF × lineup K rate, adjusted for park, umpire and handedness ([BettorEdge](https://www.bettoredge.com/post/mlb-strikeout-props-explained)). | Backbone kept. |
| Is the matchup form right? | Pitcher + batter − league on log odds is log5 / the odds-ratio method; generalized log5 predicts strikeout matchups well on about 1M PAs; small samples need Bayesian shrinkage ([SABR](https://sabr.org/journal/article/matchup-probabilities-in-major-league-baseball/), [Bayesian log5](https://pmc.ncbi.nlm.nih.gov/articles/PMC6192592)). | GLM with offset is a generalized log5 with shrinkage. Consistent with 4B's null interaction. |
| Is the times-through-order flag in the removal hazard valid? | The hitter advantage grows smoothly, with no jump at the third time through ([Brill, Deshpande & Wyner](https://arxiv.org/abs/2210.06724)), but managers act on the third time through anyway ([SABR](https://sabr.org/journal/article/balancing-starter-and-bullpen-workloads-in-a-seven-game-postseason-series/)). | Keep it in the hazard: it models the manager's decision, not hitter learning. |
| What do commercial projections add that we lack? | THE BAT X inputs include park, weather, umpire, catcher framing, bullpen and pitch counts ([RotoGrinders](https://rotogrinders.com/the-bat)); its pitcher model is built on a pitch-level stuff model ([FanGraphs](https://blogs.fangraphs.com/introducing-the-bat-x-for-pitchers-and-the-batcast-stuff-model)). Zone size moves K rate (about one K per 100 PA per inch of zone bottom, [CMU](https://www.ml.cmu.edu/research/dap-papers/F16/dap_brodie_adam.pdf)). | Experiments 4F (park, umpire, framing) and 4G (stuff). Bullpen fatigue for the hazard is still open. |
| Off-the-shelf alternatives? | No mature open-source prop or start simulator; hobby simulators only. NGBoost/LightGBM/CatBoost count objectives are generic benchmarks ([NGBoost](https://arxiv.org/abs/1910.03225)). | Keep the in-house model; a boosted benchmark belongs in 4E. |
| Are strikeout props beatable? | No rigorous published study; "props are softer than sides" is practitioner opinion only. | Only our own timestamped quotes and closing-line comparison can show an edge (0B, 5). |

### 4F · Park, umpire and catcher framing — `pipeline/projections/features/context.py`

- [x] `game_officials` table and `mlb props officials --start --end` (`pipeline/ingest/officials.py`): umpires from MLB box scores, separate from starter labels. Loaded 2021–2026. Plate assignments are published on game day, so live use must capture them with an observed time (0B).
- [x] Pregame features, all from strictly earlier dates: park K log-odds vs the home team's road games (3 years), plate umpire K log-odds vs league (2 years), and called strikes above a location-bin expectation per take for the catcher of the pitcher's previous start (1 year; expectations from earlier seasons only). Enabled by `mlb props evaluate --context`; variants `exp-k+park-v1`, `exp-k+umpire-v1`, `exp-k+framing-v1`, `exp-k+context-v1`.
- [x] Results, 2024 and 2025 with history from 2022, paired against `glm-4b+bf+ramp-v1` (negative RPS is better). Coverage: park and umpire 100%, framing 98% (pitchers whose previous start had no tracked catcher).

| Variant | 2024 RPS diff | 2025 RPS diff | Pooled RPS, 95% | Pooled log score, 95% | Coefficient per SD |
|---|---:|---:|---|---|---|
| + park | −0.0041 | +0.0007 | −0.0043 to +0.0009 | −0.0003 to +0.0034 | +0.045 to +0.051 |
| + umpire | −0.0002 | −0.0002 | −0.0006 to +0.0003 | −0.0002 to +0.0005 | +0.009 to +0.011 |
| + framing | −0.0003 | +0.0000 | −0.0008 to +0.0005 | −0.0003 to +0.0007 | +0.008 to +0.015 |
| + all three | −0.0047 | +0.0003 | −0.0051 to +0.0008 | +0.0001 to +0.0043 | as above |
| + all three + stuff | −0.0057 | +0.0008 | −0.0058 to +0.0010 | +0.0006 to +0.0053 | stuff +0.077 to +0.083 |

- Not accepted under the RPS rule: no pooled RPS interval excludes zero, and every gain comes from 2024 while 2025 is flat or slightly worse. Log score improves for the combined variants, so they stay registered as candidates for 4E blending rather than being deleted.
- Umpire and framing effects are real but tiny after shrinkage: the umpire feature's spread is 0.031 log-odds (about ±0.7% K per BF, ±0.15 K per start), framing even smaller. Neither moves forecasts enough to show up in scores. This is consistent with the research saying zone effects are small per game.
- Park carries the most weight (+0.05 per SD, stable) but overlaps with the home/away term already in the model.

### 4G · Pitch-level stuff model — `pipeline/projections/models/stuff.py`

- [x] Whiff-per-swing classifier (scikit-learn HistGradientBoosting) on pitch type, velocity, spin, axis, extension, release, movement and separation from the game's primary fastball; left-handers mirrored; location excluded. The model scoring season Y trains only on seasons before Y. `mlb props stuff --seasons 2022,2023,2024,2025 --output <file>` writes per-start sums; `evaluate --stuff <file>` adds `stuff_whiff` (shrunk rolling mean) and `stuff_delta` (last start minus window), variant `exp-k+stuff-v1`.
- [x] Pitch-level holdout, each season scored by a model trained on earlier seasons: AUC 0.630–0.633 against 0.598–0.601 for pitch type alone; log loss 0.545–0.551 against 0.552–0.559.
- [x] Start-level result: not accepted. Coefficients are stable and large (+0.08 per SD for `stuff_whiff`, +0.02 to +0.03 for `stuff_delta`), but paired RPS against `glm-4b+bf+ramp-v1` is −0.0031 to +0.0018 pooled (2024 −0.0013, 2025 −0.0001; log score −0.0003 to +0.0034). Gains concentrate where the research said they would, but none is significant: a pitcher's first five starts of a season −0.0027 (−0.0065 to +0.0013), career starts 1–14 −0.0014, established pitchers after five starts −0.0000. Interpretation: with ten-start windows the outcome rates already capture most of what stuff measures.
- [ ] Possible follow-ups if revisited: add location (a "Location+" companion), pitch-type-specific stuff matched to the 4B lineup vulnerability, or use stuff to set per-pitcher shrinkage strength.

## 5 · Price offers and settle paper selections

- [ ] Match each immutable forecast to the latest active quote observed by the decision time. Set a configurable maximum quote age. Skip stale, suspended, mismatched or unresolved offers and log why.
- [ ] Compute win, push and loss probabilities directly from the count distribution. For decimal odds d, expected net units per unit risked equal `p_win × (d − 1) − p_loss`. Fair decimal odds equal `(1 − p_push) / p_win` for positive win probability.
- [ ] For a market benchmark, normalize reciprocal decimal prices from opposing sides at the same book, line and snapshot. Compare against model probability conditional on no push. Flag one-sided markets.
- [ ] Selection rule decided 2026-12-13 (owner): no paper selections on a pitcher's first five starts of each season (`season_start_number` 0–4). Those starts are still forecast and scored. Debut starts have no forecast at all.
- [ ] Freeze eligibility, price selection and paper staking rules before evaluation. Store the observed quote, decision, model version, rule version and reason. Prevent repeated captures from counting as independent selections.
- [ ] Settle against official results and versioned book rules. Test integer pushes, half lines, scratches, postponements, voids and stat corrections. Keep closing quotes isolated from pregame features.
- [ ] Report quote coverage, selection count, net units, ROI, drawdown, same-line closing price movement and date-block uncertainty intervals. Show missing closes explicitly.

**Done when** a fixture slate can be replayed from snapshots through settlement with unchanged decisions and totals. A later better quote must never replace the price used for a decision.

## 6 · Deliver the daily workflow

- [ ] Add read-only Litestar routes under `backend/api/` with Pydantic responses and queries in `backend/services/`. Serve the slate, pitcher distribution and evaluation history from persisted runs.
- [ ] Register Props in `frontend/src/App.tsx`. Show game time, pitcher, market, line, book, quote age, model probability, fair price, expected value and data status. Add pitcher detail and calibration views.
- [ ] Run the daily sequence through the existing CLI. Refresh inputs, snapshot forecasts, capture decisions, reconcile completed games and publish results. Make retries idempotent. Display stale or missing data instead of silently reusing old forecasts.
- [ ] Run a prospective paper trial with a frozen model and selection policy. Review missed games, scratches, calibration and returns separately from historical experiments.

**Done when** a user can trace a displayed selection through its forecast, inputs, price and settlement, including on an empty slate or after a failed refresh.

## 7 · More markets

- [ ] Extend to walks and hits allowed, then batter markets and DFS points from the joint simulation. Require independent labels, benchmarks, settlement fixtures and calibration reports for each new target.

## Verification and work log

The commands below use existing project tooling. The `mlb props audit` command is implemented.

- Run `uv run --extra dev pytest` and `uv run --extra dev ruff check pipeline backend tests` for Python changes. Record any unavailable services or pre-existing failures.
- For frontend changes run `yarn lint` and `yarn build` from `frontend/`. Check populated, empty and stale slates.
- Keep network-free fixtures in `tests/`. Run live reconciliation separately and record dates, counts and exceptions.

| Date | Step | Evidence and decisions | Next action |
|---|---|---|---|
| 2026-12-13 | Planning | Reviewed schema, ingestion, CLI and dependencies. No live audit yet. | Implement 0A with fixtures. |
| 2026-12-13 | 0A | Six audit tests and Ruff passed. Full suite had 40 passes, 8 failures (leaderboard HTTP 500s and missing SOCKS support), 5 ClickHouse errors. April 2025 audit stopped at localhost:8123 connection refused. | Repeat April with ClickHouse running and schedule access, then audit all seasons before selecting backfills or a holdout. |
| 2026-12-13 | 0A live retry | Two April 2025 runs returned 389 completed games, no duplicate schedule rows and all three tables unavailable. SHOW TABLES returned no tables in mlb. The temporary audit environment used socksio for proxy support. | Check Docker volumes. Compose previously used clickhouse_data and now uses clickhouse_data_v2. Historical data location remains unknown. |
| 2026-12-13 | 0A pilot | Initialized schema, loaded 30 teams and verified April 2025 twice with identical JSON. Fixed rain finals. All 55 tests and Ruff passed. | Monitor historical load and audit each season. |
| 2026-12-13 | Phase 1 sample | 63 tests passed, Ruff clean. All 2,348 starts through June 23 retained. Official labels and play-level reconciliation verified with two missing tracking flags. | Build prior-day features on verified games. Resume the interrupted multi-season load when source access returns. |
| 2026-12-13 | Historical backfill resumed | Recovered 777861. Verified 1,266 games through June 30 across all four sources with no duplicate pitch keys. All 66 tests and Ruff passed. | Check final log for gaps, then audit each season. |
| 2026-12-13 | 2025 audit and replay | All 2,429 games present in each source. 712,315 pitches, no duplicate keys, 220 context mismatches, no join inflation. All four totals matched for 4,858 starters. Two runs produced identical inputs, features, forecasts and scores. 73 tests passed and Ruff clean. | Verify prior-season coverage before warm-start comparison. 2024 was in progress at last check. |
| 2026-12-13 | Session handoff | Previous backfill stopped on an MLB API network restriction. Last local counts showed all 2025 games and partial 2024 coverage (356 games with pitches, 264 with plays and starts). No 2021–2023 or 2026 games were loaded at that check. | Verify the local database and any active writer before resuming. Continue Phase 3 with 2026 held out. |
| 2026-12-13 | Roadmap | Reordered around modeling: 3B harness, 3C diagnostics, 4A–4E modeling, then pricing and the page. Market capture deferred (see next row). | Build 3B. |
| 2026-12-13 | 3B and 3C | Added `mlb props evaluate` and the 2026 guard. 76 tests passed and Ruff clean. 2025 evaluation reproduced replay MAE (1.8415 and 1.9167). Realized-BF diagnostic −4.8% RPS, U-shaped PIT, warm start −0.0125 RPS concentrated in April and May. Backfill running (2023 at 1,724 games; 2024–2026 complete). | Fit dispersion in folds, then the 4A GLM vehicle. Audit 2023 and 2024 when the backfill finishes. |
| 2026-12-13 | Priority | Owner decision: distribution quality before odds. 0B moved to last, with an optional capture trial in the first weeks of the 2027 season. | Continue 3C. |
| 2026-12-13 | 3C and 4A | Beta-binomial accepted (flat PIT, RPS −0.0007 to −0.0042, concentration 75). Added the fold-fitted GLM rate model and three ablation variants. Full variant RPS 1.2599 against 1.2768, paired −0.025 to −0.0097. 80 tests passed and Ruff clean. | Per-feature shrinkage, then new pitch-level groups (zone and chase, put-away, velocity delta, arsenal, hand splits). |
| 2026-12-13 | 0A and 1, 2021–2024 | Backfill finished. Audits complete for 2021–2024: every scheduled game present in pitches, plays and runners; no duplicate keys; 172–241 context mismatches and 28–37 unmatched plays per season; no join inflation. Starter reconciliation passed for all four seasons (4,856–4,860 starts; only mid-PA flags, 28–36 per season). | Use 2022+ history by default. |
| 2026-12-13 | 4A | Per-feature shrinkage accepted. Added 18 pitch metrics to the history query (feature version starter-v2) and five groups. Put-away and arsenal accepted on 2024 and 2025 pooled; swinging strike and command rejected; velocity neutral. Frozen `glm-4a-v1`: RPS 1.2588 (2024) and 1.2555 (2025) against 1.2742 and 1.2753. 82 tests passed and Ruff clean. | 4B projected lineups and batter features. |
| 2026-12-13 | 0A and 1, 2026 | Backfill confirmed finished (no loader running). 2026 coverage only, no model scoring: all 2,429 scheduled games in pitches, plays and runners; no duplicate keys; 149 context mismatches; 40 unmatched plays; no join inflation. 4,858 starters reconciled, 24 mid-PA flags. Holdout confirmed eligible. | 4B. |
| 2026-12-13 | 4B | Matchup features with projected and actual lineups, centered interaction after an uncentered version tracked pitcher quality. Lineup and mix exposure accepted, interaction rejected; frozen `glm-4b-v1` RPS 1.2499 (2024) and 1.2479 (2025). `--lineups projected` is now the default. 87 tests passed and Ruff clean. | Decide 4D vs 4C; fit 4B priors in folds. |
| 2026-12-13 | 4D | Added last-start and season-start-number features and a fold-fitted BF distribution. `glm-4b+bf-v1` beats `glm-4b-v1` by 0.0060 RPS pooled (−0.0097 to −0.0022). 88 tests passed and Ruff clean. | Outs baseline, then removal hazard and simulation. |
| 2026-12-13 | 4D outs | `evaluate --target outs` with a trailing empirical baseline and fitted outs. Decile-conditional residuals and day of year fixed outs calibration (v2). `outs-fitted-v2` beats the trailing baseline by 0.097–0.142 RPS (2024) and 0.102–0.142 (2025). Owner kept 2026 locked until one final scoring. 89 tests passed and Ruff clean. | Removal hazard and joint simulation. |
| 2026-12-13 | Eligibility | Calibration by experience is fine for strikeouts; debut starts were biased high. Owner excluded starts without an earlier eligible start from forecasts and training. 90 tests passed and Ruff clean. | Removal hazard and joint simulation. |
| 2026-12-13 | Selection rule | Early-season bias found in starts 2–5 (+0.3 K, +0.3 to +0.6 outs), spread fine. Owner rule: keep forecasting and scoring them, but no paper selections on a pitcher's first five starts each season. Recorded under step 5. | Removal hazard and joint simulation; ramp-up term. |
| 2026-12-13 | Ramp-up | Per-start indicators for a pitcher's first five starts in the workload model and rate GLM. Outs bias in starts 2–5 down to +0.07 to +0.39; strikeout bias to −0.04 to +0.17. New strikeout model `glm-4b+bf+ramp-v1`. 90 tests passed and Ruff clean. | Removal hazard and joint simulation. |
| 2026-12-13 | 4D simulation | PA simulation with fold-fitted removal hazard. Workload matches actual percentiles; baserunning outs and double-play-conditional pools fixed an outs-per-BF gap. Ties the K model, loses to fitted outs on RPS, but gets joint K–outs frequencies right where the product of marginals understates them by about 25%. 93 tests passed and Ruff clean. | 4E comparison and ensemble, or 0B lineup capture. |
| 2026-12-13 | 4F and 4G | Research review recorded in "Research notes". Loaded umpires 2021–2026 (`game_officials`). Park, umpire, framing and pitch-level stuff features built leak-free and tested on 2024–2025. None clears the paired RPS bar; combined context plus stuff improves log score (+0.0006 to +0.0053) and 2024 RPS, flat in 2025. Kept as 4E candidates. 97 tests passed and Ruff clean. | 4E comparison and blend, then freeze and score 2026 once; or 0B lineup and umpire capture. |
| 2026-12-13 | 4E | Linear-pool blend with EM weights fit on earlier folds; continuous 2023–2025 run. Strikeout `blend-v1` pooled RPS −0.0043 (−0.0070 to −0.0018) vs current, accepted as the holdout candidate. Outs blend ties on RPS, log score +0.032 to +0.068; `outs-fitted-v3` stays primary pending owner choice. 2026 not scored. 99 tests passed and Ruff clean. | Owner: outs choice; then freeze and score 2026 once, or 0B capture. |
