"""Single-writer, resumable regular-season backfill, keyed by MLB game ID."""

import fcntl
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import click
import httpx
import polars as pl
from loguru import logger
from pybaseball.statcast import _SC_SMALL_REQUEST, statcast_ds

from pipeline.db import get_client
from pipeline.ingest.boxscores import fetch_box, store_starts
from pipeline.ingest.plays import (
    MLB_API,
    _insert_batch,
    _resolve_team_abbreviations,
    fetch_schedule,
    parse_game,
)
from pipeline.ingest.statcast import insert_pitches, transform_statcast_df
from pipeline.schema import PITCHER_GAME_LOGS_DDL

TABLES = ("pitches", "game_plays", "play_runners", "pitcher_game_logs")


def existing(client, table, season):
    sql = f"SELECT DISTINCT game_pk FROM {table} WHERE toYear(game_date) = {{year:UInt16}}"
    if table == "pitcher_game_logs":
        sql = """SELECT game_pk FROM pitcher_game_logs FINAL
                 WHERE toYear(game_date) = {year:UInt16}
                 GROUP BY game_pk HAVING uniqExact(pitcher_id) = 2 AND countIf(isNull(pitch_hand)) = 0"""
    return {r[0] for r in client.query(sql, parameters={"year": season}).result_rows}


def retry(fetch, *args):
    """Retry reads only. A timed-out insert may already have committed."""
    for attempt in range(3):
        try:
            return fetch(*args)
        except (httpx.HTTPError, ValueError) as exc:
            delay = 2 ** (attempt + 1)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
                if status < 500 and status not in (408, 429):
                    raise
                wait = exc.response.headers.get("Retry-After", "")
                if wait.isdecimal():
                    delay = max(delay, int(wait))
                    if delay > 120:
                        raise
            if attempt == 2:
                raise
            logger.warning("{}: {}. Retrying in {}s", fetch.__name__, exc, delay)
            time.sleep(delay)


def read_game(http, game):
    pk = game["game_pk"]
    response = http.get(f"{MLB_API}/game/{pk}/playByPlay")
    response.raise_for_status()
    day = game["game_date"]
    plays, runners = parse_game(
        response.json(), pk, day, day.year, game["home_team"], game["away_team"]
    )
    if not plays:
        raise ValueError(f"Empty play feed for {pk}")
    return plays, runners


def read_pitches(http, day, missing):
    # pybaseball's own network call sets timeout=None. Keep its query and CSV parser.
    url = statcast_ds.ROOT_URL + _SC_SMALL_REQUEST.format(
        start_dt=day, end_dt=day, team=""
    )
    response = http.get(url)
    response.raise_for_status()
    data = statcast_ds.get_statcast_data_from_csv(response.text)
    if data.empty or not {
        "game_type",
        "game_pk",
        "pitch_number",
        "at_bat_number",
    } <= set(data.columns):
        raise ValueError(f"Missing pitch data for {day}")
    frame = transform_statcast_df(data).filter(
        (pl.col("game_type") == "R") & pl.col("game_pk").is_in(sorted(missing))
    )
    if (
        frame.is_empty()
        or frame.select("game_pk", "at_bat_number", "pitch_number")
        .is_duplicated()
        .any()
    ):
        raise ValueError(f"Empty or duplicate pitch keys for {day}")
    return frame


def load_week(client, http, pool, schedule, ids, loaded):
    dates = defaultdict(set)
    for pk in ids - loaded["pitches"]:
        dates[schedule[pk]["game_date"]].add(pk)
    downloads = {
        day: pool.submit(retry, read_pitches, http, day, dates[day])
        for day in sorted(dates)
    }
    frames = []
    for day, future in downloads.items():
        try:
            frames.append(future.result())
        except Exception as exc:
            logger.error("Pitch gap {}: {}", day, exc)
    if frames:
        frame = pl.concat(frames, how="vertical_relaxed")
        insert_pitches(client, frame)
        loaded["pitches"].update(frame["game_pk"].unique().to_list())

    pending = ids - (loaded["game_plays"] & loaded["play_runners"])
    futures = {
        pk: pool.submit(retry, read_game, http, schedule[pk]) for pk in sorted(pending)
    }
    plays, runners = [], []
    for pk, future in futures.items():
        try:
            p, r = future.result()
        except Exception as exc:
            logger.error("Play gap {}: {}", pk, exc)
            continue
        if pk not in loaded["game_plays"]:
            plays.extend(p)
        if pk not in loaded["play_runners"]:
            runners.extend(r)
    _insert_batch(client, plays, runners)
    boxes = [schedule[pk] for pk in sorted(ids - loaded["pitcher_game_logs"])]
    written = 0
    if boxes:
        try:
            written = store_starts(client, boxes, lambda pk: retry(fetch_box, http, pk))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.error("Starter batch incomplete for {} games: {}", len(boxes), exc)
    logger.info(
        "{} pitch rows, {} plays, {} runner rows, {} starts, {} games missing pitches",
        sum(len(f) for f in frames),
        len(plays),
        len(runners),
        written,
        len(ids - loaded["pitches"]),
    )


def load_season(client, http, pool, year):
    games = retry(fetch_schedule, date(year, 1, 1), date(year, 12, 31))
    schedule = {g["game_pk"]: g for g in _resolve_team_abbreviations(client, games)}
    if not schedule:
        raise ValueError(f"No completed games for {year}")
    loaded = {t: existing(client, t, year) for t in TABLES}
    logger.info("{} scheduled games for {}", len(schedule), year)
    first = min(g["game_date"] for g in games)
    last = max(g["game_date"] for g in games)
    while first <= last:
        end = min(first + timedelta(days=6), last)
        ids = {pk for pk, g in schedule.items() if first <= g["game_date"] <= end}
        if ids - set.intersection(*loaded.values()):
            logger.info("{} through {} | {} games", first, end, len(ids))
            load_week(client, http, pool, schedule, ids, loaded)
        first = end + timedelta(days=1)
    gaps = {t: sorted(schedule.keys() - existing(client, t, year)) for t in TABLES}
    logger.info("{} missing game IDs by source: {}", year, gaps)
    return not any(gaps.values())


@click.command()
@click.argument("seasons", nargs=-1, required=True, type=click.IntRange(2015, 2100))
def main(seasons):
    """Populate scheduled regular-season games for each listed year."""
    pending = list(dict.fromkeys(seasons))
    with (
        Path("/tmp/statcast-projections-backfill.lock").open("a+") as lock,
        httpx.Client(
            timeout=httpx.Timeout(45, connect=10), follow_redirects=True
        ) as http,
        ThreadPoolExecutor(5) as pool,
    ):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise click.ClickException(
                "A historical backfill is already running."
            ) from None
        logger.info("Backfill PID {} seasons {}", os.getpid(), pending)
        for attempt in range(2):
            failed = []
            for year in pending:
                try:
                    with get_client() as client:
                        client.command(PITCHER_GAME_LOGS_DDL)
                        if load_season(client, http, pool, year):
                            continue
                except Exception:
                    logger.exception("Season {} interrupted", year)
                failed.append(year)
            pending = failed
            if not pending:
                break
            if attempt == 0:
                logger.info("Rechecking missing games for {} in 30s", pending)
                time.sleep(30)
    if pending:
        raise click.ClickException(f"Review gaps and resume seasons {pending}")
    logger.info("All scheduled game IDs present for {}", seasons)


if __name__ == "__main__":
    main()
