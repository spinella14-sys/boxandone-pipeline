#!/usr/bin/env python3
"""
compute_college_pbp.py — what college play-by-play says that a box score can't:
where each shot came from, which makes were assisted (and who fed whom), and
what kind of turnover each one was. Written in the NBA side's own field names,
so the site's Shooting and Playmaking columns work for college unchanged.

Shot location, from ESPN's description first and its coordinates where they
exist (every game from 2025-26, televised games from 2013-14, none before).
Coordinates are feet from the basket: x across the floor (the rim at 25),
y out from the rim.
  ra         at the rim: layups, dunks, tips, alley-oops, putbacks, or within
             4.5 ft
  paint      hooks and floaters, or 4.5 to 10 ft
  short_mid  other twos — or, located, 10 to 14 ft
  long_mid_c located twos past 14 ft
  c3_l c3_r  corner threes: located, under 8 ft out from the baseline end
  atb_top    every other three (unlocated threes land here — so a corner
             share is only shown where nearly all of a player's threes are
             located; three_located says how many were)
Free throws are not shots here.

Assists: a make whose description names an assister is assisted; the
assister is credited by the zone of the make (that's {zone}_ast).

Turnovers: live (the other team is credited a steal at the same moment),
oob (a bad pass or lost ball with no steal), ofoul (offensive fouls and
charges), viol (travelling, double dribble, three and five and ten seconds,
backcourt, shot clock), other; to_pass counts bad passes of either kind.

    python3 compute_college_pbp.py check --season 2025-26   # how plays are read, nothing written
    python3 compute_college_pbp.py build                    # this season (the nightly step)
    python3 compute_college_pbp.py build --seasons 2008-09:2026-27

Writes v2/college/seasons/{season}/pbp_player.parquet (one row per player and
team) and prints, per season, the league's shot profile as a sanity check.
"""
import argparse
import os
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)
import ingest_college as C  # noqa: E402

ZONES = ["ra", "paint", "short_mid", "long_mid_c", "c3_l", "c3_r", "atb_top"]

PLAYS = """
CREATE OR REPLACE TEMP TABLE p AS
SELECT *, lower(COALESCE(text, '')) AS t, lower(COALESCE(type, '')) AS ty,
       CASE WHEN x IS NOT NULL AND y IS NOT NULL THEN sqrt((x - 25) * (x - 25) + y * y) END AS dist
FROM read_parquet(?, union_by_name = true)
"""

SHOTS = """
CREATE OR REPLACE TEMP TABLE s AS
WITH f AS (
  SELECT *, scoring AS made,
         (t LIKE '%three point%' OR t LIKE '%3-pt%' OR t LIKE '%3pt%' OR value = 3) AS three,
         (t LIKE '%layup%' OR t LIKE '%lay up%' OR t LIKE '%dunk%' OR t LIKE '%tip%' OR t LIKE '%alley%'
          OR t LIKE '%putback%' OR t LIKE '%put back%' OR ty LIKE '%layup%' OR ty LIKE '%dunk%'
          OR ty LIKE '%tip%') AS rimtext,
         (t LIKE '%hook%' OR t LIKE '%floater%' OR t LIKE '%floating%' OR ty LIKE '%hook%') AS painttext,
         (p2 IS NOT NULL AND t LIKE '%assist%') AS assisted
  FROM p
  WHERE shooting AND p1 IS NOT NULL AND t NOT LIKE '%free throw%' AND ty NOT LIKE '%freethrow%'
)
SELECT *, CASE
    WHEN three AND dist IS NOT NULL AND y < 8 THEN CASE WHEN x < 25 THEN 'c3_l' ELSE 'c3_r' END
    WHEN three THEN 'atb_top'
    WHEN rimtext OR dist <= 4.5 THEN 'ra'
    WHEN painttext OR dist <= 10 THEN 'paint'
    WHEN dist > 14 THEN 'long_mid_c'
    ELSE 'short_mid' END AS zone
FROM f
"""

TURNOVERS = """
CREATE OR REPLACE TEMP TABLE tov AS
WITH st AS (SELECT DISTINCT game_id, period, secs_left FROM p WHERE t LIKE '%steal%' AND t NOT LIKE '%turnover%')
SELECT o.game_id, o.team_id, o.p1 AS espn_id,
       (st.game_id IS NOT NULL OR o.t LIKE '%steal%') AS stolen,
       (o.t LIKE '%bad pass%') AS pass,
       (o.t LIKE '%lost ball%') AS lost,
       (o.t LIKE '%offensive foul%' OR o.t LIKE '%charge%' OR o.ty LIKE '%offensive foul%') AS ofoul,
       (o.t LIKE '%travel%' OR o.t LIKE '%double dribble%' OR o.t LIKE '%second%' OR o.t LIKE '%backcourt%'
        OR o.t LIKE '%shot clock%' OR o.t LIKE '%violation%' OR o.t LIKE '%palming%' OR o.t LIKE '%carry%') AS viol
FROM p o
LEFT JOIN st ON st.game_id = o.game_id AND st.period = o.period AND st.secs_left = o.secs_left
WHERE o.t LIKE '%turnover%' AND o.p1 IS NOT NULL
"""

PLAYER = """
WITH sh AS (
  SELECT p1 AS espn_id, team_id, %s,
         COUNT(*) FILTER (WHERE three AND dist IS NOT NULL) AS three_located,
         COUNT(*) FILTER (WHERE three) AS three_pbp, COUNT(*) AS fga_pbp
  FROM s GROUP BY 1, 2
), fed AS (
  SELECT p2 AS espn_id, team_id, %s
  FROM s WHERE made AND assisted GROUP BY 1, 2
), tv AS (
  SELECT espn_id, team_id,
         COUNT(*) FILTER (WHERE stolen) AS to_live,
         COUNT(*) FILTER (WHERE NOT stolen AND NOT ofoul AND NOT viol AND (pass OR lost)) AS to_oob,
         COUNT(*) FILTER (WHERE NOT stolen AND ofoul) AS to_ofoul,
         COUNT(*) FILTER (WHERE NOT stolen AND NOT ofoul AND viol) AS to_viol,
         COUNT(*) FILTER (WHERE NOT stolen AND NOT ofoul AND NOT viol AND NOT pass AND NOT lost) AS to_other,
         COUNT(*) FILTER (WHERE pass) AS to_pass
  FROM tov GROUP BY 1, 2
), ids AS (
  SELECT espn_id, team_id FROM sh UNION SELECT espn_id, team_id FROM fed UNION SELECT espn_id, team_id FROM tv
)
SELECT ids.espn_id, ids.team_id, ? AS season, sh.* EXCLUDE (espn_id, team_id), fed.* EXCLUDE (espn_id, team_id),
       tv.* EXCLUDE (espn_id, team_id)
FROM ids
LEFT JOIN sh USING (espn_id, team_id) LEFT JOIN fed USING (espn_id, team_id) LEFT JOIN tv USING (espn_id, team_id)
WHERE ids.espn_id IS NOT NULL
""" % (
    ", ".join("COUNT(*) FILTER (WHERE zone = '{z}') AS {z}_fga, "
              "COUNT(*) FILTER (WHERE zone = '{z}' AND made) AS {z}_fgm, "
              "COUNT(*) FILTER (WHERE zone = '{z}' AND made AND assisted) AS {z}_fgm_ast".format(z=z) for z in ZONES),
    ", ".join("COUNT(*) FILTER (WHERE zone = '{z}') AS {z}_ast".format(z=z) for z in ZONES))


def load(con, s3, bucket, season, tmp):
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix="%s/seasons/%s/pbp/" % (C.PREFIX, season)):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    paths = []
    for k in sorted(keys):
        p = os.path.join(tmp, k.replace("/", "_"))
        s3.download_file(bucket, k, p)
        paths.append(p)
    if not paths:
        return False
    con.execute(PLAYS, [paths])
    con.execute(SHOTS)
    con.execute(TURNOVERS)
    return True


def profile(con, season):
    r = con.execute("""
        SELECT COUNT(*),
               AVG(CASE WHEN zone = 'ra' THEN 1.0 ELSE 0 END), AVG(CASE WHEN zone = 'paint' THEN 1.0 ELSE 0 END),
               AVG(CASE WHEN zone IN ('short_mid', 'long_mid_c') THEN 1.0 ELSE 0 END),
               AVG(CASE WHEN three THEN 1.0 ELSE 0 END),
               AVG(CASE WHEN made THEN 1.0 ELSE 0 END) FILTER (WHERE zone = 'ra'),
               AVG(CASE WHEN made THEN 1.0 ELSE 0 END) FILTER (WHERE zone IN ('short_mid', 'long_mid_c')),
               AVG(CASE WHEN made THEN 1.0 ELSE 0 END) FILTER (WHERE three),
               AVG(CASE WHEN assisted THEN 1.0 ELSE 0 END) FILTER (WHERE made),
               AVG(CASE WHEN dist IS NOT NULL THEN 1.0 ELSE 0 END)
        FROM s""").fetchone()
    t = con.execute("SELECT COUNT(*), AVG(stolen::INT), AVG(pass::INT), AVG(ofoul::INT), AVG(viol::INT) FROM tov").fetchone()
    print("  %s: %d shots — rim %.0f%%, paint %.0f%%, mid %.0f%%, three %.0f%% · FG%% rim %.0f, mid %.0f, three %.0f · "
          "%.0f%% of makes assisted · %.0f%% located" % (season, r[0], 100 * r[1], 100 * r[2], 100 * r[3], 100 * r[4],
                                                         100 * (r[5] or 0), 100 * (r[6] or 0), 100 * (r[7] or 0),
                                                         100 * (r[8] or 0), 100 * r[9]))
    print("      %d turnovers — %.0f%% stolen, %.0f%% bad passes, %.0f%% offensive fouls, %.0f%% violations"
          % (t[0], 100 * (t[1] or 0), 100 * (t[2] or 0), 100 * (t[3] or 0), 100 * (t[4] or 0)))


def cmd_check(season):
    import duckdb
    s3, bucket = C.s3c()
    con = duckdb.connect()
    with tempfile.TemporaryDirectory() as tmp:
        if not load(con, s3, bucket, season, tmp):
            sys.exit("  no play-by-play for %s" % season)
        profile(con, season)
        print("\n  shooting plays by ESPN type, and how they're read (most common first):")
        for ty, zone, n, ex in con.execute("""
                SELECT type, zone, COUNT(*), ANY_VALUE(text) FROM s GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 30""").fetchall():
            print("    %-26s %-10s %7d  e.g. %s" % ((ty or "")[:26], zone, n, (ex or "")[:80]))
        print("\n  turnover plays (most common descriptions, names removed):")
        for kind, n, ex in con.execute("""
                SELECT regexp_replace(lower(text), '^[^a-z]*([a-z.''-]+ ){1,3}', '') AS k, COUNT(*), ANY_VALUE(text)
                FROM p WHERE t LIKE '%turnover%' GROUP BY 1 ORDER BY 2 DESC LIMIT 15""").fetchall():
            print("    %7d  %s" % (n, (ex or "")[:90]))
        print("\n  located shots, mean distance by reading: %s" % ", ".join(
            "%s %.1f ft" % (z, d) for z, d in con.execute(
                "SELECT zone, AVG(dist) FROM s WHERE dist IS NOT NULL GROUP BY 1 ORDER BY 2").fetchall()))


def cmd_build(seasons):
    import duckdb
    s3, bucket = C.s3c()
    for season in seasons:
        con = duckdb.connect()
        with tempfile.TemporaryDirectory() as tmp:
            if not load(con, s3, bucket, season, tmp):
                print("  %s: no play-by-play" % season)
                continue
            profile(con, season)
            out = os.path.join(tmp, "pbp_player.parquet")
            # turnover kinds by era: only what this season's feed records
            stolen, passes = con.execute("SELECT AVG(stolen::INT), AVG(pass::INT) FROM tov").fetchone()
            stolen, passes = stolen or 0, passes or 0
            sel = PLAYER
            if passes < 0.05:
                drop = ["to_oob", "to_ofoul", "to_viol", "to_pass"]
                keep = ""
                if stolen >= 0.4:
                    # live, and everything else as other
                    keep = ", to_other + COALESCE(to_oob, 0) + COALESCE(to_ofoul, 0) + COALESCE(to_viol, 0) AS to_other"
                    print("      kinds not named: live (stolen) and other only")
                else:
                    drop += ["to_live", "to_other"]
                    print("      kinds not named and steals too sparse (%.0f%%) — kinds left empty" % (100 * stolen))
                sel = "SELECT * REPLACE (%s%s) FROM (%s)" % (
                    ", ".join("NULL::BIGINT AS %s" % k for k in drop), keep, PLAYER)
            con.execute("COPY (%s) TO '%s' (FORMAT PARQUET)" % (sel, out), [season])
            n = con.execute("SELECT COUNT(*) FROM read_parquet(?)", [out]).fetchone()[0]
            s3.upload_file(out, bucket, "%s/seasons/%s/pbp_player.parquet" % (C.PREFIX, season))
            print("      %d player rows written" % n)
        con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["check", "build"])
    ap.add_argument("--season")
    ap.add_argument("--seasons")
    a = ap.parse_args()
    if a.cmd == "check":
        return cmd_check(a.season or C.current_season())
    cmd_build(C.seasons_from(a.seasons or a.season or C.current_season()))


if __name__ == "__main__":
    main()
