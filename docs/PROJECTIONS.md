# Statcast Lab prop system implementation plan

**Current step — Phase 3, validate the first replay.** The 2025-only retrospective replay is reproducible. Next compare it with a replay that includes complete prior-season history. Check the backfill log and ClickHouse first. Network policy interrupted previous jobs after the session ended. Do not assume that an earlier job is still running. Keep 2026 untouched for final evaluation.

**First milestone** — Replay one historical MLB regular-season slate. For each eligible starting pitcher, show a pregame strikeout distribution, the probability of 6+ strikeouts, the observed result and the information available at prediction time. Use 5.5 as a fixed research threshold, clearly labeled as hypothetical unless an actual quote exists.

**First product release** — A daily Props page with strikeout and outs distributions, timestamped market comparisons, and a paper ledger that can be replayed after settlement. Defer DFS, batter props, automated wagering and full-game simulations.

## How to use this plan

Pick the first unchecked item with its dependencies satisfied. Keep each change small enough to review independently. Check it off after its tests pass, record evidence in the work log and update the current step. Mark unavailable integration checks as pending. Track market capture alongside modeling as soon as a usable source is available.

| Step | Deliverable | Requires |
|---|---|---|
| 0A | Coverage and join audit | Existing ClickHouse data or fixtures |
| 0B | Pregame and price snapshots | Source access or fixture importer |
| 1 | Official starter results and reconciled events | 0A |
| 2 | Pregame features | 1 |
| 3 | Replayable strikeout baseline and evaluation | 2 |
| 4 | Outs baseline and joint workload simulation | 3 |
| 5 | Fair prices and paper settlement | 0B and 3, then 4 for outs |
| 6 | Daily Props page and prospective evaluation | 5 |
| 7 | Model experiments and more markets | Stable replay and evaluation |

## 0A · Audit the data first

- [x] Add a read-only `mlb props audit --season YYYY` command in `pipeline/cli.py`. Put queries and checks in `pipeline/projections/audit.py`. Use `pipeline/db.py` for ClickHouse access.
- [x] Compare completed regular-season games from `pipeline/ingest/plays.py` with distinct game IDs in `pitches`, `game_plays` and `play_runners`. Report counts by season and month, missing games, duplicates and null IDs. A game without runner events warrants inspection, not automatic exclusion.
- [x] Test pitch uniqueness on game, at-bat and pitch number. Verify how Statcast at-bat numbers map to StatsAPI play indices using batter, pitcher and inning. Count ambiguous and unmatched rows before joining. Check for row multiplication after joins.
- [x] Add deterministic tests covering a duplicate pitch, a missing game, two games on the same date and an unmatched play. Report missing sources separately from valid zero counts.
- [ ] Run on one month and then all available seasons. Record coverage, exclusions, recommended backfills and a candidate holdout here. Do not automatically backfill or mutate existing analytics tables.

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
- [ ] Build expanding-window evaluation in `pipeline/projections/evaluation/`. Train on earlier dates and score the next month. Fit preprocessing and calibration inside each fold. Reserve the latest sufficiently complete untouched season before tuning, provisionally 2026 if eligible.
- [ ] Compare on identical starts. Report MAE for means, ranked probability score for count distributions, Brier score and reliability plots for 6+ K. Include sample sizes, skipped predictions and paired uncertainty intervals using blocks of game dates.
- [ ] Persist a run manifest with code revision, input versions, training cutoff, configuration, seed, model artifact reference and evaluation dates. Store predictions separately from observed results.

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

## 4 · Model workload and outs

- [ ] Establish a trailing empirical outs distribution before fitting a simulation. Compare against the K baseline from step 3.
- [ ] Estimate PA outcomes, pitches consumed conditional on outcome and removal probability after each PA. Use only game state available at that decision. Distinguish game endings from manager removals.
- [ ] Simulate sequentially, updating lineup position, pitch count, outs, runners and score where modeled. Handle inning boundaries and multi-out plays. Document approximations for substitutions, injuries and unusual endings.
- [ ] Save joint draws or a reproducible seed and model bundle for K, outs, BF and pitches. Check impossible states, convergence across seeds, short-start frequencies, marginal calibration and K–outs dependence.

**Done when** the simulator is evaluated against both simple baselines on the same folds. Keep the simpler production forecast for any target where complexity fails to improve validation performance.

## 5 · Price offers and settle paper selections

- [ ] Match each immutable forecast to the latest active quote observed by the decision time. Set a configurable maximum quote age. Skip stale, suspended, mismatched or unresolved offers and log why.
- [ ] Compute win, push and loss probabilities directly from the count distribution. For decimal odds d, expected net units per unit risked equal `p_win × (d − 1) − p_loss`. Fair decimal odds equal `(1 − p_push) / p_win` for positive win probability.
- [ ] For a market benchmark, normalize reciprocal decimal prices from opposing sides at the same book, line and snapshot. Compare against model probability conditional on no push. Flag one-sided markets.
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

## 7 · Test improvements one at a time

- [ ] Compare added pitch-mix, velocity and batter-vulnerability features against the same baseline on the same dates.
- [ ] Benchmark CatBoost against a hierarchical pitcher/batter logistic model. PyMC, ArviZ and scikit-learn are already declared. Add CatBoost only when needed. Check posterior diagnostics and predictive fit before promotion.
- [ ] Predeclare the primary score and acceptable calibration change for each experiment. Compare paired validation results, inference cost and coverage. Freeze the winner before evaluating the holdout once.
- [ ] Extend to walks and hits allowed, then batter markets. Require independent labels, benchmarks, settlement fixtures and calibration reports for each new target.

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
