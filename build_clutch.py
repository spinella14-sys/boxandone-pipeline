#!/usr/bin/env python3
"""
build_clutch.py — clutch minutes, from the lineup stints.

Clutch is the NBA's definition: the last five minutes of the fourth quarter
or any overtime, with the score within five points. Every stint already
carries its period, its start and end (seconds into the period) and both
teams' points, so the score at the start of each stint is the running sum of
the stints before it.

A stint counts as clutch for the part of it inside the last five minutes,
when the margin at its start was five or fewer. Its points and possessions
are shared in proportion to the seconds inside the window. Two approximations,
both small: a stint that starts at a 6-point margin and gets within five
mid-stint isn't counted, and one that starts within five and pulls away
counts until it ends.

Per player, team and season type (regular season, play-in, playoffs):
  c_min, c_games         clutch minutes he played, and games he played clutch minutes in
  c_w, c_l               his team's record in those games
  c_t_pts, c_o_pts       points for and against with him on the floor in clutch time
  c_t_poss, c_o_poss     possessions, the same
  c_share                share of his team's clutch minutes he played
  n_share                share of his team's other (non-clutch) minutes he played
  c_share_gp             share of the clutch minutes in games he played at all —
                         a player who missed games isn't marked down for them
  team_c_min, team_n_min, team_c_min_gp, team_c_games, team_c_w, team_c_l
                         the team's clutch and other minutes, its clutch minutes in
                         the games he played, and its clutch record

Only stints whose substitutions reconcile are credited to players (as in
build_onoff.py); the score and the results use every stint.

    python3 build_clutch.py build                       # every lineup season
    python3 build_clutch.py build --seasons 2026-27     # the nightly step

Writes v2/lineups/{season}_clutch.parquet.
"""
import argparse
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)

import build_onoff as BO   # noqa: E402  (stint files, seasons, the parquet writer)

WINDOW = 300.0     # the last five minutes
MARGIN = 5


def build(con, season, path):
    # start_s / end_s may run from the start of the period or of the game: measured
    # from the period's first stint, they're seconds into the period either way
    con.execute("""
        CREATE OR REPLACE TEMP TABLE st AS
        SELECT * REPLACE (start_s - p0 AS start_s, end_s - p0 AS end_s)
        FROM (SELECT *, row_number() OVER () AS rn,
                     MIN(start_s) OVER (PARTITION BY game_id, period) AS p0
              FROM read_parquet(?))""", [path])
    # the margin (home minus away) when each stint began
    con.execute("""
        CREATE OR REPLACE TEMP TABLE g AS
        SELECT *, CASE WHEN period <= 4 THEN 720.0 ELSE 300.0 END AS plen,
               coalesce(SUM(home_pts - away_pts) OVER (PARTITION BY game_id ORDER BY period, start_s, rn
                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS m0
        FROM st""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE c AS
        SELECT *, CASE WHEN period >= 4 AND abs(m0) <= %d
                       THEN greatest(0, least(end_s, plen) - greatest(start_s, plen - %f)) ELSE 0 END AS csec
        FROM g""" % (MARGIN, WINDOW))
    con.execute("CREATE OR REPLACE TEMP TABLE res AS SELECT game_id, SUM(home_pts - away_pts) AS fm FROM st GROUP BY 1")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE sd AS
        SELECT c.game_id, home AS team, home_ids AS ids, seconds, csec, reliable,
               home_pts AS tp, away_pts AS op, home_poss AS tposs, away_poss AS oposs, r.fm AS fm
        FROM c JOIN res r USING (game_id)
        UNION ALL
        SELECT c.game_id, away, away_ids, seconds, csec, reliable,
               away_pts, home_pts, away_poss, home_poss, -r.fm
        FROM c JOIN res r USING (game_id)""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE sd2 AS
        SELECT *, CASE substr(game_id, 1, 3) WHEN '002' THEN 'regular' WHEN '004' THEN 'playoff'
                                            WHEN '005' THEN 'playin' END AS stype,
               CASE WHEN seconds > 0 THEN csec / seconds ELSE 0 END AS f
        FROM sd""")
    # the team: results over every stint, minutes over the reconciled ones
    con.execute("""
        CREATE OR REPLACE TEMP TABLE tg AS          -- one row per team-game
        SELECT stype, team, game_id, MAX(fm) AS fm,
               SUM(csec) AS c_all, SUM(csec) FILTER (WHERE reliable) AS c_rel,
               SUM(seconds) FILTER (WHERE reliable) AS s_rel
        FROM sd2 WHERE stype IS NOT NULL GROUP BY 1, 2, 3""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE tm AS
        SELECT stype, team,
               SUM(coalesce(c_rel, 0)) AS team_c_sec, SUM(coalesce(s_rel, 0)) AS team_sec,
               COUNT(*) FILTER (WHERE c_all > 0) AS team_c_games,
               COUNT(*) FILTER (WHERE c_all > 0 AND fm > 0) AS team_c_w,
               COUNT(*) FILTER (WHERE c_all > 0 AND fm < 0) AS team_c_l
        FROM tg GROUP BY 1, 2""")
    # the players, over reconciled stints
    con.execute("""
        CREATE OR REPLACE TEMP TABLE pl AS
        SELECT stype, team, game_id, CAST(TRIM(x) AS BIGINT) AS nba_id, seconds, csec, f, tp, op, tposs, oposs, fm
        FROM (SELECT *, UNNEST(string_split(ids, ',')) AS x FROM sd2 WHERE reliable AND stype IS NOT NULL)
        WHERE TRIM(x) <> ''""")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE pg AS          -- one row per player-game
        SELECT stype, team, nba_id, game_id, MAX(fm) AS fm, SUM(seconds) AS on_sec, SUM(csec) AS c_sec,
               SUM(tp * f) AS c_tp, SUM(op * f) AS c_op, SUM(tposs * f) AS c_tposs, SUM(oposs * f) AS c_oposs
        FROM pl GROUP BY 1, 2, 3, 4""")
    rows = con.execute("""
        SELECT i.player_id, ? AS season, p.stype AS season_type, p.team AS team_abbr,
               ROUND(SUM(p.c_sec) / 60.0, 2) AS c_min,
               COUNT(*) FILTER (WHERE p.c_sec > 0) AS c_games,
               COUNT(*) FILTER (WHERE p.c_sec > 0 AND p.fm > 0) AS c_w,
               COUNT(*) FILTER (WHERE p.c_sec > 0 AND p.fm < 0) AS c_l,
               SUM(p.c_tp) AS c_t_pts, SUM(p.c_op) AS c_o_pts, SUM(p.c_tposs) AS c_t_poss, SUM(p.c_oposs) AS c_o_poss,
               ROUND((SUM(p.on_sec) - SUM(p.c_sec)) / 60.0, 2) AS n_min,
               SUM(p.c_sec) / nullif(t.team_c_sec, 0) AS c_share,
               (SUM(p.on_sec) - SUM(p.c_sec)) / nullif(t.team_sec - t.team_c_sec, 0) AS n_share,
               SUM(p.c_sec) / nullif(SUM(coalesce(g.c_rel, 0)), 0) AS c_share_gp,
               ROUND(t.team_c_sec / 60.0, 2) AS team_c_min,
               ROUND((t.team_sec - t.team_c_sec) / 60.0, 2) AS team_n_min,
               ROUND(SUM(coalesce(g.c_rel, 0)) / 60.0, 2) AS team_c_min_gp,
               t.team_c_games, t.team_c_w, t.team_c_l
        FROM pg p
        JOIN tm t USING (stype, team)
        LEFT JOIN tg g ON g.stype = p.stype AND g.team = p.team AND g.game_id = p.game_id
        JOIN ids i ON i.nba_id = p.nba_id
        GROUP BY i.player_id, p.stype, p.team, t.team_c_sec, t.team_sec, t.team_c_games, t.team_c_w, t.team_c_l""",
                       [season]).fetchall()
    names = [d[0] for d in con.description]
    out = [dict(zip(names, r)) for r in rows]
    if out and not any((r["c_min"] or 0) > 0 for r in out):
        # nothing counted: show how the clock looks, so the cause is visible
        for r in con.execute("""SELECT period, COUNT(*), MIN(start_s), MAX(end_s),
                                       COUNT(*) FILTER (WHERE abs(m0) <= 5) FROM g GROUP BY 1 ORDER BY 1""").fetchall():
            print("    period %s: %d stints, clock %.0f to %.0f, %d within five at the start" % r)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build"])
    ap.add_argument("--seasons")
    ap.add_argument("--no-upload", action="store_true")
    a = ap.parse_args()

    import duckdb
    import nightly2 as N
    env = N.load_env()
    s3, bucket = N.s3c(env), env["R2_BUCKET_NAME"]
    con = duckdb.connect()
    db = duckdb.connect(N.DB_PATH, read_only=True)
    ids = [(int(s), p) for s, p in db.execute(
        "SELECT source_id, player_id FROM player_identifiers WHERE source = 'nba'").fetchall() if str(s).isdigit()]
    db.close()
    con.execute("CREATE TEMP TABLE ids (nba_id BIGINT, player_id VARCHAR)")
    con.executemany("INSERT INTO ids VALUES (?, ?)", ids)

    seasons = a.seasons.split(",") if a.seasons else BO.all_seasons(N.current_season())
    for season in seasons:
        path = BO.stints_file(s3, bucket, season)
        if not path:
            print("  %s: no stints on file" % season)
            continue
        rows = build(con, season, path)
        if not rows:
            print("  %s: nothing to write" % season)
            continue
        out = os.path.join(BO.LINEUPS, "%s_clutch.parquet" % season)
        if os.path.exists(out):
            os.remove(out)
        BO.write(con, rows, out)
        reg = [r for r in rows if r["season_type"] == "regular"]
        top = sorted(reg, key=lambda r: -(r["c_min"] or 0))[:1]
        teams = {r["team_abbr"]: (r["team_c_min"] or 0, r["team_c_games"] or 0) for r in reg}
        avg = lambda i: sum(v[i] for v in teams.values()) / max(len(teams), 1)
        print("  %s: %d player-teams; a team averages %.0f clutch minutes in %.0f clutch games; most %s" % (
            season, len(rows), avg(0), avg(1),
            ("%.0f min (%s)" % (top[0]["c_min"], top[0]["player_id"])) if top else "-"))
        if not a.no_upload:
            s3.upload_file(out, bucket, "v2/lineups/%s_clutch.parquet" % season)


if __name__ == "__main__":
    main()
