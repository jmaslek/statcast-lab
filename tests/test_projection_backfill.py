from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pandas as pd

from pipeline.ingest import plays
from pipeline.projections import backfill


def test_schedule_includes_rain_finals_but_not_postponements(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            games = [
                {
                    "gamePk": pk,
                    "officialDate": "2025-04-09" if pk == 1 else "2025-04-11",
                    "resumeDate": "2025-04-11T17:00:00Z" if pk == 1 else None,
                    "status": {"statusCode": code},
                    "teams": {
                        side: {"team": {"name": side}} for side in ("home", "away")
                    },
                }
                for pk, code in enumerate(["F", "FR", "DR", "S", "I"], 1)
            ]
            return {"dates": [{"date": "2025-04-11", "games": games}]}

    monkeypatch.setattr(plays.httpx, "get", lambda *args, **kwargs: Response())
    day = date(2025, 4, 11)
    scheduled = plays.fetch_schedule(date(2025, 4, 9), day)
    assert [game["game_pk"] for game in scheduled] == [1, 2]
    assert scheduled[0]["game_date"] == date(2025, 4, 9)
    assert scheduled[0]["suspended"] and scheduled[1]["shortened"]


def test_resume_fills_each_source_independently(monkeypatch):
    day = date(2025, 4, 11)
    games = [
        {"game_pk": pk, "game_date": day, "home_team": "NYY", "away_team": "SF"}
        for pk in (1, 2, 3)
    ]
    loaded = {"pitches": {1, 2}, "game_plays": {1, 3}, "play_runners": {1, 2}}
    loaded["pitcher_game_logs"] = {1, 2, 3}
    monkeypatch.setattr(backfill, "fetch_schedule", lambda *_: games)
    monkeypatch.setattr(backfill, "existing", lambda _, t, year: loaded[t].copy())
    monkeypatch.setattr(
        backfill.statcast_ds,
        "get_statcast_data_from_csv",
        lambda *a, **kw: pd.DataFrame(
            {
                "game_pk": [1, 2, 3, 4],
                "game_type": ["R"] * 4,
                "pitch_number": [1] * 4,
                "at_bat_number": [1] * 4,
            }
        ),
    )
    monkeypatch.setattr(
        backfill, "read_game", lambda _, g: ([g["game_pk"]], [g["game_pk"]])
    )

    def pitches(_, frame):
        assert frame["game_pk"].to_list() == [3]
        assert 3 not in loaded["pitches"]
        loaded["pitches"].add(3)

    def events(_, p, r):
        assert p == sorted({1, 2, 3} - loaded["game_plays"])
        assert r == sorted({1, 2, 3} - loaded["play_runners"])
        loaded["game_plays"].update(p)
        loaded["play_runners"].update(r)

    monkeypatch.setattr(backfill, "insert_pitches", pitches)
    monkeypatch.setattr(backfill, "_insert_batch", events)
    from unittest.mock import Mock

    http = Mock()
    with ThreadPoolExecutor(2) as pool:
        for _ in range(2):
            assert backfill.load_season(None, http, pool, 2025)


def test_timeout_attempts_are_bounded(monkeypatch):
    import httpx
    import pytest

    sleeps = []
    monkeypatch.setattr(backfill.time, "sleep", sleeps.append)

    def timeout():
        raise httpx.ReadTimeout("no data")

    with pytest.raises(httpx.ReadTimeout):
        backfill.retry(timeout)
    assert sleeps == [2, 4]


def test_rate_limit_then_success(monkeypatch):
    import httpx

    sleeps = []
    monkeypatch.setattr(backfill.time, "sleep", sleeps.append)

    def fetch():
        if not sleeps:
            httpx.Response(
                429,
                request=httpx.Request("GET", "https://example.org"),
                headers={"Retry-After": "8"},
            ).raise_for_status()
        return "ok"

    assert backfill.retry(fetch) == "ok"
    assert sleeps == [8]


def test_missing_box_only(monkeypatch):
    game = {"game_pk": 1, "game_date": date(2025, 4, 4)}
    loaded = {t: {1} for t in backfill.TABLES}
    loaded["pitcher_game_logs"] = set()
    monkeypatch.setattr(backfill, "fetch_schedule", lambda *_: [game])
    monkeypatch.setattr(backfill, "_resolve_team_abbreviations", lambda _, games: games)
    monkeypatch.setattr(backfill, "existing", lambda _, t, year: loaded[t].copy())

    def store(client, games, fetch):
        assert games == [game]
        loaded["pitcher_game_logs"].add(1)
        return 2

    monkeypatch.setattr(backfill, "store_starts", store)
    assert backfill.load_season(None, None, None, 2025)
