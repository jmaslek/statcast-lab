import json
from datetime import date
from types import SimpleNamespace

from click.testing import CliRunner

from pipeline import cli
from pipeline.projections.audit import audit_season


class FixtureClient:
    def __init__(self):
        self.tables = {
            "pitches": [
                (10, 1, 1, 20, 30, 1),
                (10, 1, 1, 20, 30, 1),
                (10, 1, 2, 20, 30, 1),
                (10, 2, 1, 21, 30, 1),
            ],
            "game_plays": [
                (10, 0, 20, 30, 1),
                (10, 1, 21, 30, 1),
                (10, 2, 22, 30, 1),
                (11, 0, 24, 31, 1),
            ],
            "play_runners": [],
        }
        self.closed = False

    def query(self, sql, parameters=None):
        if sql == "SHOW TABLES":
            return SimpleNamespace(result_rows=[(name,) for name in self.tables])
        assert sql.startswith("SELECT ")
        table = sql.split(" FROM ")[1].split()[0]
        if table == "pitches":
            assert "game_type = 'R'" in sql
        assert parameters["start"].day == 1
        if parameters["start"].month == 4:
            assert parameters["end"] == date(2025, 4, 30)
            return SimpleNamespace(result_rows=self.tables[table])
        return SimpleNamespace(result_rows=[])

    def close(self):
        self.closed = True


def schedule(start, end):
    if start.month != 4:
        return []
    return [{"game_pk": key, "game_date": start} for key in (10, 11)]


def test_full_season_deterministic_and_doubleheader():
    client = FixtureClient()
    report = audit_season(client, schedule, 2025)
    assert report == audit_season(client, schedule, 2025)
    assert report["complete"]
    assert len(report["months"]) == 12
    assert report["summary"]["scheduled_games"] == 2
    april = report["months"]["2025-04"]
    sources = april["sources"]
    assert sources["pitches"]["missing_games"] == [11]
    assert sources["pitches"]["duplicate_rows"] == 1
    assert sources["game_plays"]["games"] == 2
    assert sources["play_runners"]["missing_games"] == [10, 11]
    joins = april["alignment_by_offset"]
    assert joins["0"]["context_mismatch_pitches"] == 4
    assert joins["1"]["unique_match_pitches"] == 4
    assert joins["1"]["unmatched_plays"] == 2
    assert joins["1"]["extra_join_rows"] == 0


def test_duplicate_play_multiplies_each_matching_pitch():
    client = FixtureClient()
    client.tables["game_plays"].append((10, 0, 20, 30, 1))
    april = audit_season(client, schedule, 2025, 4)["months"]["2025-04"]
    join = april["alignment_by_offset"]["1"]
    assert join["ambiguous_pitches"] == 3
    assert join["index_left_join_rows"] == 7
    assert join["extra_join_rows"] == 3


def test_missing_and_zero_ids_do_not_create_false_matches():
    client = FixtureClient()
    client.tables["pitches"] = [(10, 1, 1, None, 30, 1), (10, 2, 1, 0, 30, 1)]
    client.tables["game_plays"] = [(10, 0, None, 30, 1), (10, 1, 0, 30, 1)]
    april = audit_season(client, schedule, 2025, 4)["months"]["2025-04"]
    assert april["sources"]["pitches"]["null_id_rows"] == 1
    assert april["sources"]["pitches"]["zero_id_rows"] == 1
    assert april["alignment_by_offset"]["1"]["unmatched_pitches"] == 2


def test_schedule_failure_preserves_local_results():
    def offline(start, end):
        raise TimeoutError("offline")

    report = audit_season(FixtureClient(), offline, 2025, 4)
    april = report["months"]["2025-04"]
    assert not report["complete"]
    assert april["errors"] == {"schedule": "offline"}
    assert april["scheduled_games"] is None
    assert april["sources"]["pitches"]["missing_games"] is None
    assert april["sources"]["play_runners"]["rows"] == 0


def test_cli_reports_partial_json_and_closes_client(monkeypatch):
    client = FixtureClient()
    monkeypatch.setattr(cli, "get_client", lambda: client)
    monkeypatch.setattr(cli, "fetch_schedule", schedule)
    args = ["props", "audit", "--season", "2025", "--month", "4"]
    result = CliRunner().invoke(cli.cli, args)
    assert result.exit_code == 0
    assert client.closed
    assert list(json.loads(result.stdout)["months"]) == ["2025-04"]
    del client.tables["game_plays"]
    partial = CliRunner().invoke(cli.cli, args)
    assert partial.exit_code == 1
    april = json.loads(partial.stdout)["months"]["2025-04"]
    assert april["sources"]["game_plays"] is None
    assert april["alignment_by_offset"] is None
    assert "game_plays" in april["errors"]


def test_distinct_games_across_months_and_missing_query():
    class IntermittentClient(FixtureClient):
        def query(self, sql, parameters=None):
            if "FROM play_runners" in sql and parameters["start"].month == 5:
                raise TimeoutError("timed out")
            return super().query(sql, parameters)

    def repeated_game(start, end):
        return [{"game_pk": 10}] if start.month == 5 else schedule(start, end)

    report = audit_season(IntermittentClient(), repeated_game, 2025)
    assert report["summary"]["scheduled_games"] == 2
    assert report["summary"]["pitches.missing_games"] == [11]
    assert "play_runners.rows" not in report["summary"]
    assert report["months"]["2025-05"]["errors"] == {"play_runners": "timed out"}
