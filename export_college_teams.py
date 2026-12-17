#!/usr/bin/env python3
"""
export_college_teams.py — Division I teams, for the college team pages,
scoreboard and box scores.

Reads only what ingest_college.py already put on R2 (games, teams, team_game,
player_game for each season) and writes the small files the site loads.
No database, no ESPN.

  v2/college/team_season/{s}.parquet   one row per Division I team: record
                                       (overall, conference, home/away/neutral,
                                       postseason, NCAA tournament), points for
                                       and against (pts_for, pts_against, every
                                       game), box-score totals for the team
                                       and its opponents, possessions, minutes
  v2/college/box/{s}/{team_id}.parquet every player line from every game that
                                       team played, both sides, with our player
                                       id where we have one: a game page or a
                                       team page loads ~30 KB, not the season
  v2/college/team_history.parquet      every team_season row, all seasons

A team is Division I when its conference is one of ESPN's Division I
conferences, or (independents) it played 8+ games with box scores.

    python3 export_college_teams.py build --seasons 2008-09:2026-27
    python3 export_college_teams.py nightly         # this season, then history
    python3 export_college_teams.py notes --season 2024-25   # postseason labels, to check
"""
import argparse
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import ingest_college as IC   # noqa: E402  (its R2 client, season helpers, KNOWN_CONF)

PREFIX = IC.PREFIX
D1_MIN_GAMES = IC.D1_MIN_GAMES
UPLOADERS = 10                 # matches boto3's default connection pool
STAT = ["pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "orb", "drb", "trb",
        "ast", "stl", "blk", "tov", "pf"]

# ESPN labels NCAA tournament games "Men's Basketball Championship - <region> - <round>"
NCAA_NOTE = "(note ILIKE '%men''s basketball championship%' OR note ILIKE 'ncaa%tournament%')"


def season_files(s3, bucket, season, tmp):
    """Local paths of a season's ingest files; None when the season has no games."""
    out = {}
    for name in ("games", "teams", "team_game", "player_game"):
        p = os.path.join(tmp, "%s_%s.parquet" % (name, season))
        if not IC.r2_get(s3, bucket, "%s/seasons/%s/%s.parquet" % (PREFIX, season, name), p):
            if name in ("games", "teams"):
                return None
            p = None
        out[name] = p
    return out


def build_season(s3, bucket, season, tmp, conf_ids, ids_path, log=print):
    import duckdb
    t0 = time.time()
    f = season_files(s3, bucket, season, tmp)
    if not f:
        log("  %s: no games on file — skipped" % season)
        return 0
    c = duckdb.connect()
    c.execute("CREATE TABLE g AS SELECT * FROM read_parquet(?) WHERE final AND home_score IS NOT NULL "
              "AND away_score IS NOT NULL AND (home_score > 0 OR away_score > 0) "
              "AND coalesce(season_type, 'regular') IN ('regular', 'postseason')", [f["games"]])
    c.execute("CREATE TABLE tm AS SELECT * FROM read_parquet(?)", [f["teams"]])
    if f["team_game"]:
        c.execute("CREATE TABLE tg AS SELECT * FROM read_parquet(?) WHERE game_id IN (SELECT game_id FROM g)", [f["team_game"]])
    else:
        c.execute("CREATE TABLE tg (game_id VARCHAR, team_id VARCHAR, opp_id VARCHAR)")
    c.execute("CREATE TABLE conf AS SELECT unnest(?::VARCHAR[]) AS conference_id", [sorted(conf_ids)])

    # each team's side of each game
    c.execute("""
        CREATE TABLE side AS
        SELECT game_id, game_date, season_type, coalesce(conf_game, false) AS conf_game,
               coalesce(neutral, false) AS neutral, note, periods,
               home_id AS team_id, away_id AS opp_id, home_score AS pf, away_score AS pa, true AS home
        FROM g
        UNION ALL
        SELECT game_id, game_date, season_type, coalesce(conf_game, false), coalesce(neutral, false), note, periods,
               away_id, home_id, away_score, home_score, false
        FROM g""")
    # Division I: a Division I conference, or an independent seen often enough
    c.execute("""
        CREATE TABLE d1 AS
        SELECT DISTINCT s.team_id FROM side s
        LEFT JOIN tm ON tm.team_id = s.team_id
        WHERE tm.conference_id IN (SELECT conference_id FROM conf)
           OR s.team_id IN (SELECT team_id FROM side GROUP BY 1 HAVING COUNT(*) >= %d)""" % D1_MIN_GAMES)

    box_sums = ", ".join("SUM(t.%s) AS %s, SUM(o.%s) AS opp_%s" % (k, k, k, k) for k in STAT)
    out = os.path.join(tmp, "ts_%s.parquet" % season)
    c.execute("""
        COPY (
        WITH rec AS (
          SELECT team_id,
                 COUNT(*) AS games,
                 COUNT(*) FILTER (WHERE pf > pa) AS w,
                 COUNT(*) FILTER (WHERE pf < pa) AS l,
                 COUNT(*) FILTER (WHERE pf > pa AND conf_game AND season_type = 'regular') AS conf_w,
                 COUNT(*) FILTER (WHERE pf < pa AND conf_game AND season_type = 'regular') AS conf_l,
                 COUNT(*) FILTER (WHERE pf > pa AND home AND NOT neutral) AS home_w,
                 COUNT(*) FILTER (WHERE pf < pa AND home AND NOT neutral) AS home_l,
                 COUNT(*) FILTER (WHERE pf > pa AND NOT home AND NOT neutral) AS away_w,
                 COUNT(*) FILTER (WHERE pf < pa AND NOT home AND NOT neutral) AS away_l,
                 COUNT(*) FILTER (WHERE pf > pa AND neutral) AS neutral_w,
                 COUNT(*) FILTER (WHERE pf < pa AND neutral) AS neutral_l,
                 COUNT(*) FILTER (WHERE pf > pa AND season_type = 'postseason') AS post_w,
                 COUNT(*) FILTER (WHERE pf < pa AND season_type = 'postseason') AS post_l,
                 COUNT(*) FILTER (WHERE pf > pa AND season_type = 'postseason' AND %(ncaa)s) AS ncaa_w,
                 COUNT(*) FILTER (WHERE pf < pa AND season_type = 'postseason' AND %(ncaa)s) AS ncaa_l,
                 SUM(pf) AS pts_for, SUM(pa) AS pts_against,
                 arg_max(note, game_date) FILTER (WHERE season_type = 'postseason') AS last_note,
                 arg_max(CASE WHEN pf > pa THEN 'W' ELSE 'L' END, game_date)
                     FILTER (WHERE season_type = 'postseason') AS last_result,
                 max(game_date) AS last_game
          FROM side WHERE team_id IN (SELECT team_id FROM d1) GROUP BY 1),
        box AS (
          SELECT t.team_id, COUNT(*) AS gp,
                 SUM(5 * (40 + 5 * greatest(coalesce(s.periods, 2) - 2, 0))) AS team_mp,
                 %(box)s
          FROM tg t JOIN tg o ON o.game_id = t.game_id AND o.team_id = t.opp_id
          JOIN side s ON s.game_id = t.game_id AND s.team_id = t.team_id
          WHERE t.team_id IN (SELECT team_id FROM d1)
          GROUP BY 1)
        SELECT r.team_id, '%(season)s' AS season, tm.location, tm.name, tm.display_name, tm.abbr,
               tm.color, tm.alt_color, tm.logo, tm.conference_id,
               r.* EXCLUDE (team_id),
               coalesce(b.gp, 0) AS gp, b.* EXCLUDE (team_id, gp),
               (0.5 * ((b.fga + 0.44 * b.fta - b.orb + b.tov)
                       + (b.opp_fga + 0.44 * b.opp_fta - b.opp_orb + b.opp_tov)))::DOUBLE AS poss_est
        FROM rec r
        LEFT JOIN box b USING (team_id)
        LEFT JOIN (SELECT * FROM tm QUALIFY row_number() OVER (PARTITION BY team_id ORDER BY season DESC) = 1) tm
               USING (team_id)
        ORDER BY r.team_id
        ) TO '%(out)s' (FORMAT PARQUET, COMPRESSION ZSTD)"""
              % {"ncaa": NCAA_NOTE, "box": box_sums, "season": season, "out": out})
    s3.upload_file(out, bucket, "%s/team_season/%s.parquet" % (PREFIX, season))
    nteams, nbox = c.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE gp > 0) FROM read_parquet(?)", [out]).fetchone()

    # box scores, one file per Division I team: every line from every game it played
    nfiles = 0
    if f["player_game"]:
        c.execute("CREATE TABLE ids AS SELECT espn_id, player_id FROM read_parquet(?)", [ids_path])
        part = os.path.join(tmp, "box_%s" % season)
        c.execute("""
            COPY (
              SELECT k.team_key, i.player_id, p.*
              FROM read_parquet('%s') p
              JOIN (SELECT game_id, team_id AS team_key FROM side
                    WHERE team_id IN (SELECT team_id FROM d1)) k USING (game_id)
              LEFT JOIN ids i USING (espn_id)
              ORDER BY k.team_key, p.game_date, p.game_id, p.team_id, p.starter DESC, p.mp DESC NULLS LAST
            ) TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD, PARTITION_BY (team_key), OVERWRITE_OR_IGNORE)"""
                  % (f["player_game"], part))
        jobs = []
        for d in os.listdir(part):
            if d.startswith("team_key="):
                src = os.path.join(part, d)
                jobs.append((os.path.join(src, sorted(os.listdir(src))[0]),
                             "%s/box/%s/%s.parquet" % (PREFIX, season, d.split("=", 1)[1])))
        with ThreadPoolExecutor(UPLOADERS) as ex:
            list(ex.map(lambda j: s3.upload_file(j[0], bucket, j[1]), jobs))
        nfiles = len(jobs)
    c.close()
    log("  %s: %d Division I teams (%d with box scores), %d box files, %.0fs"
        % (season, nteams, nbox, nfiles, time.time() - t0))
    return nteams


def rebuild_history(s3, bucket, tmp, log=print):
    import duckdb
    paths = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/team_season/" % PREFIX):
        for o in page.get("Contents", []):
            if o["Key"].endswith(".parquet"):
                p = os.path.join(tmp, "hist_" + os.path.basename(o["Key"]))
                s3.download_file(bucket, o["Key"], p)
                paths.append(p)
    if not paths:
        return
    out = os.path.join(tmp, "team_history.parquet")
    duckdb.connect().execute(
        "COPY (SELECT * FROM read_parquet(%s, union_by_name=true) ORDER BY team_id, season) "
        "TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (repr(sorted(paths)), out))
    s3.upload_file(out, bucket, "%s/team_history.parquet" % PREFIX)
    log("  team_history: %d seasons" % len(paths))


def setup(s3, bucket, tmp):
    """Division I conference ids, and the ESPN id -> player id map."""
    conf_ids = set(IC.KNOWN_CONF)
    for r in IC.r2_rows(s3, bucket, "%s/conferences.parquet" % PREFIX, tmp):
        if r.get("conference_id") not in (None, ""):
            conf_ids.add(str(r["conference_id"]))
    ids = os.path.join(tmp, "college_players.parquet")
    if not IC.r2_get(s3, bucket, "%s/players.parquet" % PREFIX, ids):
        import duckdb
        duckdb.connect().execute("COPY (SELECT NULL::VARCHAR AS espn_id, NULL::VARCHAR AS player_id WHERE false) "
                                 "TO '%s' (FORMAT PARQUET)" % ids)
    return conf_ids, ids


def cmd_build(seasons):
    s3, bucket = IC.s3c()
    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        conf_ids, ids = setup(s3, bucket, tmp)
        for s in seasons:
            with tempfile.TemporaryDirectory(dir=tmp) as st:
                build_season(s3, bucket, s, st, conf_ids, ids)
        rebuild_history(s3, bucket, tmp)
    print("  done in %.0fs" % (time.time() - t0))


def cmd_notes(season):
    """Every postseason label ESPN used that season, with how many games carry it."""
    import duckdb
    s3, bucket = IC.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "g.parquet")
        if not IC.r2_get(s3, bucket, "%s/seasons/%s/games.parquet" % (PREFIX, season), p):
            sys.exit("  no games for %s" % season)
        rows = duckdb.connect().execute(
            "SELECT %s AS ncaa, regexp_replace(coalesce(note, '(none)'), ' - [^-]*$', '') AS label, COUNT(*) "
            "FROM read_parquet(?) WHERE season_type = 'postseason' GROUP BY 1, 2 ORDER BY 1 DESC, 3 DESC"
            % NCAA_NOTE, [p]).fetchall()
    for ncaa, label, n in rows:
        print("  %s %4d  %s" % ("NCAA" if ncaa else "    ", n, label))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "nightly", "notes"])
    ap.add_argument("--seasons")
    ap.add_argument("--season")
    a = ap.parse_args()
    cur = IC.current_season()
    if a.cmd == "notes":
        return cmd_notes(a.season or cur)
    cmd_build(IC.seasons_from(a.seasons or a.season or cur) if a.cmd == "build" else [cur])


if __name__ == "__main__":
    main()
