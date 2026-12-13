"""Read-only coverage checks on raw rows, including unmerged replacement rows."""

from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date

# Key columns first, then matchup context. Read only one month at a time.
COLUMNS = {
    "pitches": "game_pk, at_bat_number, pitch_number, batter, pitcher, inning",
    "game_plays": "game_pk, at_bat_index, batter_id, pitcher_id, inning",
    "play_runners": "game_pk, at_bat_index, runner_id, play_event_index, batter_id, pitcher_id",
}
KEY_SIZE = {"pitches": 3, "game_plays": 2, "play_runners": 4}
ID_COLUMNS = {
    "pitches": (0, 3, 4),
    "game_plays": (0, 2, 3),
    "play_runners": (0, 2, 4, 5),
}


def source_counts(table, rows, games, expected):
    keys = Counter(row[: KEY_SIZE[table]] for row in rows)
    return {
        "rows": len(rows),
        "games": len(games),
        "missing_games": sorted(expected - games) if expected is not None else None,
        "extra_games": sorted(games - expected) if expected is not None else None,
        "duplicate_keys": sum(n > 1 for n in keys.values()),
        "duplicate_rows": len(rows) - len(keys),
        "null_id_rows": sum(any(r[i] is None for i in ID_COLUMNS[table]) for r in rows),
        "zero_id_rows": sum(any(r[i] == 0 for i in ID_COLUMNS[table]) for r in rows),
    }


def alignment(pitches, plays, offset):
    """Compare candidate index offsets without materializing a many-to-many join."""
    by_index = defaultdict(Counter)
    for game, index, batter, pitcher, inning in plays:
        if game and index is not None:
            by_index[game, index][batter, pitcher, inning] += 1

    matched = set()
    unmatched = ambiguous = conflicts = extra = 0
    for game, number, _, batter, pitcher, inning in pitches:
        key = (game, number - offset) if number is not None else None
        candidates = by_index.get(key, {})
        extra += max(0, sum(candidates.values()) - 1)
        context = (batter, pitcher, inning)
        count = candidates.get(context, 0) if all(context) else 0
        if count == 0:
            unmatched += 1
            conflicts += bool(candidates)
        else:
            matched.add((key, context))
            ambiguous += count > 1

    matched_plays = sum(by_index[key][context] for key, context in matched)
    return {
        "unique_match_pitches": len(pitches) - unmatched - ambiguous,
        "ambiguous_pitches": ambiguous,
        "unmatched_pitches": unmatched,
        "context_mismatch_pitches": conflicts,
        "unmatched_plays": len(plays) - matched_plays,
        "index_left_join_rows": len(pitches) + extra,
        "extra_join_rows": extra,
    }


def audit_month(client, fetch_schedule, season, month, tables):
    start = date(season, month, 1)
    end = date(season, month, monthrange(season, month)[1])
    errors = {}
    expected = None
    try:
        schedule = [g["game_pk"] for g in fetch_schedule(start, end)]
        expected = set(schedule)
    except Exception as exc:
        errors["schedule"] = str(exc)

    rows = {}
    sources = {}
    game_ids = {"schedule": expected}
    for table, columns in COLUMNS.items():
        sources[table] = None
        if table not in tables:
            errors[table] = "Table unavailable"
            continue
        sql = f"SELECT {columns} FROM {table} WHERE game_date BETWEEN {{start:Date}} AND {{end:Date}}"
        if table == "pitches":
            sql += " AND game_type = 'R'"
        try:
            rows[table] = client.query(
                sql, parameters={"start": start, "end": end}
            ).result_rows
        except Exception as exc:
            errors[table] = str(exc)
            continue
        game_ids[table] = {row[0] for row in rows[table] if row[0]}
        sources[table] = source_counts(table, rows[table], game_ids[table], expected)

    joins = None
    if "pitches" in rows and "game_plays" in rows:
        joins = {
            str(offset): alignment(rows["pitches"], rows["game_plays"], offset)
            for offset in (0, 1)
        }
    return {
        "scheduled_games": len(expected) if expected is not None else None,
        "duplicate_schedule_rows": len(schedule) - len(expected)
        if expected is not None
        else None,
        "sources": sources,
        "alignment_by_offset": joins,
        "errors": errors,
    }, game_ids


def audit_season(client, fetch_schedule, season, month=None):
    tables = {r[0] for r in client.query("SHOW TABLES").result_rows}
    months = {}
    games = {name: set() for name in ("schedule", *COLUMNS)}
    totals = Counter()
    for m in [month] if month else range(1, 13):
        report, game_ids = audit_month(client, fetch_schedule, season, m, tables)
        months[f"{season}-{m:02}"] = report
        for name in list(games):
            if game_ids.get(name) is None:
                # Never present partial coverage as a complete period.
                del games[name]
            else:
                games[name].update(game_ids[name])
        for name, counts in report["sources"].items():
            if counts is not None:
                for metric, value in counts.items():
                    if isinstance(value, int) and metric != "games":
                        totals[f"{name}.{metric}"] += value
        for offset, counts in (report["alignment_by_offset"] or {}).items():
            for metric, value in counts.items():
                totals[f"offset_{offset}.{metric}"] += value

    expected = games.get("schedule")
    summary = {"scheduled_games": len(expected) if expected is not None else None}
    for name in COLUMNS:
        if name in games:
            summary[f"{name}.games"] = len(games[name])
            if expected is not None:
                summary[f"{name}.missing_games"] = sorted(expected - games[name])
                summary[f"{name}.extra_games"] = sorted(games[name] - expected)
    for metric, count in totals.items():
        source = metric.split(".")[0]
        if source in games or (
            source.startswith("offset_") and {"pitches", "game_plays"} <= games.keys()
        ):
            summary[metric] = count

    return {
        "season": season,
        "complete": not any(r["errors"] for r in months.values()),
        "summary": summary,
        "months": months,
    }
