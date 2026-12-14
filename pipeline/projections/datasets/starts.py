"""Reconstruct starter workload and compare to immutable box-score labels."""

from collections import Counter, defaultdict

import polars as pl


def workload(plays, pitches, runner_outs):
    """Inputs are ordered by play. A runner-only play does not advance the lineup."""
    totals = defaultdict(Counter)
    score = defaultdict(lambda: (0, 0))
    for game, index, inning, half, pitcher, batter, event, home, away in plays:
        key = game, index
        tracked = pitches.get(key, [])
        thrown = Counter(
            p
            for p, desc, _, _ in tracked
            if desc not in ("automatic_ball", "automatic_strike")
        )
        participants = list(dict.fromkeys([pitch[0] for pitch in tracked] + [pitcher]))
        before_home, before_away = score[game]
        score[game] = home, away
        is_pa = (
            bool(event)
            and not event.startswith(("pickoff", "caught_stealing", "stolen_base"))
            and event
            not in {"other_out", "wild_pitch", "passed_ball", "balk", "game_advisory"}
        )
        charged = pitcher
        if event == "walk" and len(participants) == 2:
            # Attribute inherited walks using the count at the pitching change.
            inherited = next(((b, s) for p, _, b, s in tracked if p == pitcher), None)
            if inherited in {(2, 0), (2, 1), (3, 0), (3, 1), (3, 2)}:
                charged = participants[0]
        for p in participants:
            counts = totals[game, p]
            final = p == pitcher
            row = dict(
                game_pk=game,
                at_bat_index=index,
                pitcher_id=p,
                batter_id=batter,
                inning=inning,
                half=half,
                home_before=before_home,
                away_before=before_away,
                bf_before=counts["batters_faced"],
                pitches_before=counts["pitches_thrown"],
                outs_before=counts["outs_recorded"],
                pitcher_change=len(participants) > 1,
                order_pass=1 + counts["batters_faced"] // 9,
                missing_tracking=not tracked and is_pa and event != "intent_walk",
                event=event if final else None,
                pitches_thrown=thrown[p],
                strikeouts=int(
                    final and event in ("strikeout", "strikeout_double_play")
                ),
                outs_recorded=runner_outs.get(key, 0) if final else 0,
                batters_faced=int(p == charged and is_pa),
            )
            for field in (
                "batters_faced",
                "strikeouts",
                "outs_recorded",
                "pitches_thrown",
            ):
                counts[field] += row[field]
            yield row


def starter_events(client, start, end):
    params = {"start": start, "end": end}

    def read(sql):
        return client.query(sql, parameters=params).result_rows

    starts = client.query(
        """
        SELECT game_pk, pitcher_id, strikeouts, outs_recorded, batters_faced, pitches_thrown
        FROM pitcher_game_logs FINAL WHERE game_date BETWEEN {start:Date} AND {end:Date}
    """,
        parameters=params,
    )
    if not starts.result_rows:
        raise ValueError("No starter logs in range. Load box scores first.")
    labels = pl.DataFrame(
        starts.result_rows, schema=list(starts.column_names), orient="row"
    )
    if (
        labels.group_by("game_pk")
        .agg(pl.col("pitcher_id").n_unique())
        .filter(pl.col("pitcher_id") != 2)
        .height
    ):
        raise ValueError("Expected two distinct starters per game.")
    absent = read("""
        SELECT DISTINCT game_pk FROM game_plays
        WHERE game_date BETWEEN {start:Date} AND {end:Date}
        AND game_pk NOT IN (SELECT game_pk FROM pitcher_game_logs FINAL)
    """)
    if absent:
        raise ValueError(
            f"Missing starter logs for {len(absent)} games. Run with --refresh."
        )
    # A resumed game can have different source dates. Join only on game identity.
    params = {"ids": labels["game_pk"].unique().to_list()}
    pitches = defaultdict(list)
    for game, index, pitcher, desc, balls, strikes in read("""
        SELECT game_pk, at_bat_number - 1, pitcher, description, balls, strikes FROM pitches
        WHERE game_pk IN {ids:Array(UInt32)} AND game_type = 'R'
        ORDER BY game_pk, at_bat_number, pitch_number
    """):
        pitches[game, index].append((pitcher, desc, balls, strikes))
    outs = {
        (g, i): n
        for g, i, n in read("""
        SELECT game_pk, at_bat_index, countIf(is_out = 1) FROM play_runners FINAL
        WHERE game_pk IN {ids:Array(UInt32)} GROUP BY game_pk, at_bat_index
    """)
    }
    plays = read("""
        SELECT game_pk, at_bat_index, inning, half_inning, pitcher_id, batter_id,
               event_type, home_score, away_score FROM game_plays FINAL
        WHERE game_pk IN {ids:Array(UInt32)}
        ORDER BY game_pk, at_bat_index
    """)
    starters = set(labels.select("game_pk", "pitcher_id").iter_rows())
    events = [
        r
        for r in workload(plays, pitches, outs)
        if (r["game_pk"], r["pitcher_id"]) in starters
    ]
    return labels, pl.DataFrame(events, infer_schema_length=None)


def reconcile(labels, events):
    keys = ["game_pk", "pitcher_id"]
    fields = ["strikeouts", "outs_recorded", "batters_faced", "pitches_thrown"]
    if events.is_empty():
        return labels.select(keys).with_columns(pl.lit("missing_plays").alias("reason"))
    derived = events.group_by(keys).agg(
        *[pl.col(f).sum().alias(f + "_derived") for f in fields],
        pl.col("pitcher_change").any(),
        pl.col("missing_tracking").any(),
    )
    joined = labels.join(derived, on=keys, how="left", validate="1:1")
    problems = []
    for row in joined.iter_rows(named=True):
        reasons = []
        if row["strikeouts_derived"] is None:
            reasons.append("missing_plays")
        else:
            for f in fields:
                if row[f] is not None and row[f] != row[f + "_derived"]:
                    reasons.append(f + "_mismatch")
            if row["missing_tracking"]:
                reasons.append("missing_tracking")
            if row["pitcher_change"]:
                reasons.append("mid_pa_change")
        for reason in reasons:
            problems.append({**row, "reason": reason})
    return pl.DataFrame(problems, infer_schema_length=None)
