"""Umpire assignments per game, from MLB box scores (`officials`).

Why: experiment 4F in docs/PROJECTIONS.md tests whether the home-plate umpire's
strike-zone tendency improves strikeout forecasts. Commercial projections (THE BAT X)
use it and zone size measurably moves strikeout rates. Plate assignments are
published by MLB on game day, before first pitch, so they are pregame-legal; live
capture (step 0B) must record them with an observed time like lineups.

Separate from pitcher_game_logs on purpose: starter labels are versioned by source
hash and must not change because officials were added.
"""

from concurrent.futures import ThreadPoolExecutor

import httpx

from pipeline.ingest.boxscores import fetch_box
from pipeline.ingest.plays import fetch_schedule


def parse_officials(game_pk, box):
    return [
        dict(
            game_pk=game_pk,
            official_type=o["officialType"],
            official_id=o["official"]["id"],
            official_name=o["official"].get("fullName", ""),
        )
        for o in box.get("officials", [])
        if o.get("official", {}).get("id")
    ]


def load_officials(client, start, end, workers=5):
    """Fetch box scores for completed games without stored officials. Idempotent."""
    games = [g["game_pk"] for g in fetch_schedule(start, end)]
    have = {
        g for (g,) in client.query(
            "SELECT DISTINCT game_pk FROM game_officials WHERE game_pk IN {ids:Array(UInt32)}",
            parameters={"ids": games},
        ).result_rows
    } if games else set()
    todo = [g for g in games if g not in have]
    inserted = 0
    with httpx.Client(timeout=35) as http, ThreadPoolExecutor(workers) as pool:
        for i in range(0, len(todo), 200):
            batch = todo[i : i + 200]
            rows = [r for g, box in zip(batch, pool.map(lambda pk: fetch_box(http, pk), batch)) for r in parse_officials(g, box)]
            if rows:
                client.insert("game_officials", [list(r.values()) for r in rows], column_names=list(rows[0]))
                inserted += len(rows)
    return {"games": len(games), "fetched": len(todo), "rows": inserted}
