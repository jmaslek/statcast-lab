# Statcast Lab

Statcast Lab computes baseball metrics from pitch-level Statcast and MLB play-by-play data. Extend the existing analytics app into a personal MLB player prop research system. Preserve the existing leaderboards, visualizations and ingestion workflows.

## Goal

Answer two questions separately.

1. Can pitch-level matchup and workload information improve starting pitcher strikeout and outs distributions over simple rolling baselines?
2. At prices actually available before a game, how do those forecasts perform against the market in prospective paper testing?

The first milestone is a replay of one historical regular-season slate. For each eligible starter, show the pregame strikeout distribution, P(6+ K), the actual result and the inputs available at prediction time. Treat 5.5 as a hypothetical threshold unless a recorded offer exists.

The first release should let a user trace a daily Props page entry from forecast and quoted odds through paper settlement. Defer DFS, batter markets, full-game simulation and automated wagering.

## Start a session

1. Read the current step and latest work log entry in [docs/PROJECTIONS.md](docs/PROJECTIONS.md). That file owns progress, dependencies and completion criteria.
2. Check `git status --short` and inspect the relevant source and tests. Preserve unrelated work.
3. For an open-ended request to continue, pick the first unchecked task whose dependencies are met. Follow a specific user request when given.
4. Verify the change, then update the checklist, current step and work log with results, pending checks and the next action. Keep changing status in the plan so this overview stays useful.

The current phase lives in the implementation plan. Check local ClickHouse coverage before replaying historical data. Data volumes and job logs are machine-local. If ClickHouse is unavailable, use deterministic fixtures and record which live checks remain pending. Reserve 2026 for the final holdout.

## Repository map

| Area | Starting point |
|---|---|
| Setup and existing workflows | [README.md](README.md) |
| Baseball definitions and assumptions | [docs/METHODOLOGY.md](docs/METHODOLOGY.md) |
| Click CLI, ClickHouse DDL and client | `pipeline/cli.py`, `pipeline/schema.py`, `pipeline/db.py` |
| Pitch data, schedule and play-by-play | `pipeline/ingest/statcast.py`, `pipeline/ingest/plays.py` |
| Existing metric definitions | `pipeline/compute/`, especially `arsenal.py` and `platoon_splits.py` |
| Projection datasets, features, models and evaluation | `pipeline/projections/`, exposed through the `mlb props` CLI group |
| Litestar API and Pydantic models | `backend/api/`, `backend/services/`, `backend/models/` |
| React and TypeScript UI | `frontend/src/App.tsx`, `frontend/src/pages/`, `frontend/src/hooks/` |
| Python tests and fixtures | `tests/` |

Use Python 3.13+, uv, Polars and ClickHouse. Reuse the existing application and add dependencies as the relevant experiment requires them.

## Research rules

- Use official box scores for starter outcomes. Reconcile against plays and pitches. Store integer outs (`5.2` innings means 17 outs). Keep genuine short starts.
- Use only inputs known by the forecast cutoff. Season aggregates can contain future games. Recompute features from eligible history and test that future data cannot change past forecasts.
- Separate retrospective reconstructions from prospective forecasts. Never substitute final lineups, realized workload or closing prices for missing pregame inputs.
- Compare models on the same starts using chronological folds. Evaluate calibration and count distributions before interpreting paper returns. Reserve an untouched holdout before tuning.
- Preserve timestamped quotes, predictions, model versions and decisions. Report exclusions, uncertainty and missing data. A good forecast alone does not establish a betting edge.

## Verification

Run from the repository root for Python changes.

```sh
uv run --extra dev pytest
uv run --extra dev ruff check pipeline backend tests
```

For frontend changes, run `yarn lint` and `yarn build` from `frontend/`. Keep fixture tests independent of external services. Record live reconciliation separately, including the dates checked and any mismatches.
