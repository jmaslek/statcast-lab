"""Versioned starter labels from MLB's game-level pitching statistics."""

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor

import httpx

from pipeline.ingest.plays import MLB_API, fetch_schedule


def innings_to_outs(value: str) -> int:
    match = re.fullmatch(r"(\d+)(?:\.([012]))?", value)
    if not match:
        raise ValueError(f"Invalid baseball innings: {value!r}")
    return 3 * int(match[1]) + int(match[2] or 0)


def parse_starters(game, box, hands):
    teams = box["teams"]
    starts = []
    for side, opponent in (("home", "away"), ("away", "home")):
        team = teams[side]
        staff = [
            (p["person"]["id"], p["stats"]["pitching"])
            for p in team["players"].values()
            if p["stats"].get("pitching", {}).get("gamesPitched")
            or p["stats"].get("pitching", {}).get("gamesStarted")
        ]
        starters = [(pk, s) for pk, s in staff if s.get("gamesStarted") == 1]
        if len(starters) != 1:
            raise ValueError(f"{game['game_pk']} {side}: expected one starter")
        pitcher, stats = starters[0]
        outs = innings_to_outs(stats["inningsPitched"])
        if stats.get("outs", outs) != outs:
            raise ValueError(f"Inconsistent outs for pitcher {pitcher}")
        bulk = [pk for pk, s in staff if pk != pitcher and (s.get("outs") or 0) >= 9]
        row = dict(
            game_pk=game["game_pk"],
            game_date=game["game_date"],
            team_id=team["team"]["id"],
            opponent_id=teams[opponent]["team"]["id"],
            is_home=int(side == "home"),
            pitcher_id=pitcher,
            pitch_hand=hands.get((game["game_pk"], pitcher)),
            strikeouts=stats["strikeOuts"],
            outs_recorded=outs,
            batters_faced=stats.get("battersFaced"),
            pitches_thrown=stats.get("numberOfPitches", stats.get("pitchesThrown")),
            walks=stats.get("baseOnBalls"),
            hits=stats.get("hits"),
            home_runs=stats.get("homeRuns"),
            earned_runs=stats.get("earnedRuns"),
            shortened=game.get("shortened", False),
            suspended=game.get("suspended", False),
            early_exit=outs < 9,
            possible_opener=outs <= 6 and bool(bulk),
            bulk_candidates=sorted(bulk),
        )
        row["source_hash"] = hashlib.sha256(
            json.dumps([row, stats], sort_keys=True, default=str).encode()
        ).hexdigest()
        starts.append(row)
    if (
        starts[0]["team_id"] == starts[1]["team_id"]
        or starts[0]["pitcher_id"] == starts[1]["pitcher_id"]
    ):
        raise ValueError(f"Duplicate starter or team in {game['game_pk']}")
    return starts


def fetch_box(http, pk):
    response = http.get(f"{MLB_API}/game/{pk}/boxscore")
    response.raise_for_status()
    return response.json()


def store_starts(client, games, fetch):
    """Validate a batch before writing, and skip unchanged game/team versions."""
    if not games:
        return 0
    ids = {"ids": [g["game_pk"] for g in games]}
    hands = {
        (g, p): hand
        for g, p, hand in client.query(
            """SELECT game_pk, pitcher_id, argMin(pitch_hand, at_bat_index)
           FROM game_plays FINAL WHERE game_pk IN {ids:Array(UInt32)}
           AND pitch_hand IN ('L','R') GROUP BY game_pk, pitcher_id""",
            parameters=ids,
        ).result_rows
    }
    existing = {
        (g, side): digest
        for g, side, digest in client.query(
            """SELECT game_pk, is_home, source_hash FROM pitcher_game_logs FINAL
           WHERE game_pk IN {ids:Array(UInt32)}""",
            parameters=ids,
        ).result_rows
    }
    with ThreadPoolExecutor(5) as pool:
        boxes = pool.map(fetch, ids["ids"])
        rows = [
            row
            for g, box in zip(games, boxes, strict=True)
            for row in parse_starters(g, box, hands)
            if existing.get((row["game_pk"], row["is_home"])) != row["source_hash"]
        ]
    if rows:
        client.insert(
            "pitcher_game_logs",
            [list(r.values()) for r in rows],
            column_names=list(rows[0]),
        )
    return len(rows)


def load_starts(client, start, end):
    games = {g["game_pk"]: g for g in fetch_schedule(start, end)}
    ordered = list(games.values())
    with httpx.Client(timeout=35) as http:
        changed = sum(
            store_starts(client, ordered[i : i + 50], lambda pk: fetch_box(http, pk))
            for i in range(0, len(ordered), 50)
        )
    return {
        "games": len(games),
        "starts": 2 * len(games),
        "inserted_or_updated": changed,
    }
